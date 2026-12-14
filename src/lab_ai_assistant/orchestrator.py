"""Lab orchestration and execution layer for custom-topology MicroCloud workflows."""

import csv
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import re
import select
import shlex
import signal
import subprocess
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from lab_ai_assistant.ai_engine import AIEngine
from lab_ai_assistant.config import Config, get_snap_root
from lab_ai_assistant.doc_fetcher import DocFetcher
from lab_ai_assistant.planning import (
    CPU_OVERCOMMIT_RATIO,
    LAB_OVERCOMMIT_POLICY,
    RAM_OVERCOMMIT_RATIO,
    SEGREGATED_NETWORK_MODE,
    STANDARD_NETWORK_MODE,
    STRICT_CAPACITY_POLICY,
    ApprovalManager,
    CapacitySnapshot,
    EnvironmentSnapshot,
    ExecutionPlan,
    LXDResourceManifest,
    PlanValidation,
    PlanValidator,
    TopologySpec,
    action_is_mutating,
    classify_pending_plan_input,
)
from lab_ai_assistant.sizing import HostAwareSizing, SizingAdvisor
from lab_ai_assistant.tools import get_tool_definitions, validate_tool_parameters
from lab_ai_assistant.ui import ChatUI
from lab_ai_assistant.verification import ClusterVerifier
from lab_ai_assistant.versions import load_versions

logger = logging.getLogger(__name__)

UI_WIDTH = 78
MIN_OVERCOMMIT_RUNTIME_RAM_MB = 8 * 1024


class LabOrchestrator:
    """Main orchestration layer for MicroCloud lab automation."""

    def __init__(self, config: Config):
        self.config = config
        self.ai_engine = AIEngine(config)
        self.sizing_advisor = SizingAdvisor()
        self.doc_fetcher = DocFetcher(cache_dir=config.state_dir)
        self.deployment_history: list[dict[str, Any]] = []
        self.ui = ChatUI()
        # Let the engine surface transient runtime notices (for example a local
        # model reloading after an idle unload) instead of appearing frozen.
        self.ai_engine.status_notifier = lambda message: self.ui.print_phase("thinking", message)
        # Show answer text as it is generated so long replies feel responsive.
        self.ai_engine.stream_callback = self.ui.stream_preview
        self.plan_validator = PlanValidator()
        self.approval_manager = ApprovalManager()
        self.cluster_verifier = ClusterVerifier(config.terraform_dir)
        # Cache for host-state grounding so we don't re-shell out every turn.
        self._host_state_cache: dict[str, Any] | None = None
        self._host_state_cache_ts: float = 0.0
        self._host_state_ttl: float = 60.0
        self._infrastructure_lock_fd: int | None = None
        self._load_history()

    def bootstrap_host(self) -> str:
        """Prepare the host and install the inference snap.

        Streams output live so the user can see progress and respond to sudo prompts.
        """
        script_args: dict[Path, list[str]] = {
            # Honour a configured engine so bootstrap and runtime agree on which
            # snap this host should use.
            self.config.install_inference_script: ["--engine", self.config.inference_engine],
        }
        for script in [self.config.prep_host_script, self.config.install_inference_script]:
            if not script.exists():
                print(f"[warn] Script not found, skipping: {script}")
                continue
            print(f"\n--- {script.name} ---")
            result = subprocess.run(
                ["bash", str(script), *script_args.get(script, [])],
                cwd=self.config.repo_root,
                env=self._script_environment(),
                # No capture_output — output goes directly to the terminal
            )
            if result.returncode != 0:
                raise RuntimeError(f"{script.name} failed (exit {result.returncode})")
        return "Bootstrap complete. Run 'lab-ai check' to verify the inference service."

    def _build_welcome_host_summary(self) -> str:
        """Build a concise one-line live host summary for the welcome banner."""
        try:
            state = self._collect_host_state()
            cpu = int(state.get("cpu_cores", 0) or 0)
            ram_gb = round(int(state.get("ram_total_mb", 0) or 0) / 1024)
            free_gib = int(state.get("storage_available_gib", 0) or 0)
            pool = state.get("primary_pool", "default")
            if not cpu or not ram_gb:
                return ""
            return f"Host: {cpu} CPUs · {ram_gb} GB RAM · {free_gib} GiB free in '{pool}'"
        except Exception:
            return ""

    def start_chat(self):
        """Start interactive chat session."""
        if not self.ai_engine.is_available():
            raise RuntimeError(
                f"Inference engine not available at {self.ai_engine.runtime_endpoint}\n"
                "Please verify the snap service is running and INFERENCE_HOST points to the correct endpoint."
            )

        runtime = self.ai_engine.get_runtime_info()
        model_label = f"{self.config.inference_engine} · {runtime.get('model', self.config.inference_model)}"
        self.ui.print_welcome(
            model_info=model_label,
            host_summary=self._build_welcome_host_summary(),
        )

        while True:
            try:
                user_input = self.ui.get_user_input()
                if not user_input:
                    continue
                if user_input.lower() == "quit":
                    self.ui.print_ai_status("Session ended. Goodbye!")
                    break
                if user_input.lower() == "help":
                    self.ui.print_help()
                    continue
                if user_input.lower() == "sizing tiers":
                    self.ui.print_ai_response(self.sizing_advisor.describe_tiers())
                    continue
                if user_input.lower() == "sizing":
                    self.ui.print_ai_response(self._sizing_recommendation({}))
                    continue

                with self.ui.thinking_indicator("AI is analyzing your request"):
                    response = self._process_user_input(user_input)

                self._print_assistant_response(response)

            except KeyboardInterrupt:
                self.ui.print_ai_status("Session ended. Goodbye!")
                break
            except Exception as exc:
                logger.error(f"Error in chat loop: {exc}")
                self.ui.print_error(str(exc))

    def _process_user_input(self, user_message: str) -> str:
        """Process user input through the agentic loop.

        The loop runs until the AI returns no tool call (final answer) or
        the maximum number of tool rounds is reached.
        """
        pending_response = self._handle_pending_confirmation(user_message)
        if pending_response is not None:
            return pending_response

        # Ground the model in real host capacity + active environments before it
        # reasons. Cached for a short TTL so this is cheap on every turn.
        self._refresh_ai_environment_context()

        ai_response = self.ai_engine.chat(user_message)
        return self._run_agent_loop(user_message, ai_response)

    def _run_agent_loop(self, user_message: str, ai_response: dict[str, Any]) -> str:
        """Run bounded AI/tool iterations, requiring a validated plan for mutations."""
        max_tool_rounds = 5

        for _round in range(max_tool_rounds):
            if ai_response.get("error"):
                return str(ai_response.get("content", "An error occurred"))

            action = ai_response.get("action")
            message = ai_response.get("message") or ai_response.get("content", "")
            reasoning = ai_response.get("reasoning", "")

            # No tool call → this is the final user-facing answer
            if not action:
                self.ai_engine.cancel_pending_tool_call(
                    "unknown",
                    "Native tool call did not include a valid action name",
                )
                return self._compose_user_facing_response(message, reasoning)

            parameters = ai_response.get("parameters", {})
            requested_action = str(action)
            action = self._resolve_tool_action(action, message, reasoning, parameters, user_message)

            if not action:
                self.ai_engine.cancel_pending_tool_call(
                    requested_action,
                    "Unknown or unsupported tool action",
                )
                return self._compose_user_facing_response(message, reasoning)

            parameters = self._normalize_model_parameters(action, parameters)
            is_valid, error_msg = validate_tool_parameters(action, parameters)
            if not is_valid:
                feedback = f"Error: tool request rejected by schema validation: {error_msg}"
                ai_response = self.ai_engine.feed_tool_result(action, feedback)
                continue

            if action in {"get_sizing_recommendation", "propose_custom_topology"}:
                parameters = dict(parameters)
                if reasoning and not parameters.get("reasoning"):
                    parameters["reasoning"] = reasoning
            elif message or reasoning:
                rendered_plan = self._compose_user_facing_response(message, reasoning)
                if rendered_plan:
                    self.ui.print_ai_plan(rendered_plan)

            if action_is_mutating(action, parameters):
                try:
                    plan = self._build_execution_plan(action, parameters, message, reasoning)
                except (TypeError, ValueError, RuntimeError) as exc:
                    feedback = f"Error: execution plan could not be built: {exc}"
                    ai_response = self.ai_engine.feed_tool_result(action, feedback)
                    continue

                validation = self.plan_validator.validate(plan)
                if not validation.valid:
                    overcommit_plan = self._build_lab_overcommit_plan(
                        plan,
                        validation.errors,
                    )
                    if overcommit_plan is not None:
                        evidence = self._format_overcommit_evidence(
                            overcommit_plan, include_topology=True
                        )
                        decision = self.ai_engine.assess_lab_overcommit(
                            user_message,
                            evidence,
                        )
                        rationale = str(decision.get("rationale", "")).strip()
                        if decision.get("recommend") is True and rationale:
                            approved_plan = overcommit_plan.model_copy(
                                update={
                                    "summary": (
                                        f"{overcommit_plan.summary}\n" f"AI rationale: {rationale}"
                                    ),
                                    "warnings": (
                                        *overcommit_plan.warnings,
                                        "RAM uses a bounded lab fallback. Simultaneous "
                                        "peak memory use can cause swapping or OOM.",
                                    ),
                                }
                            )
                            self.approval_manager.request(approved_plan)
                            return (
                                "__CONFIRM__:"
                                f"{self._format_plan_for_confirmation(approved_plan)}"
                            )

                        self.ai_engine.cancel_pending_tool_call(
                            action,
                            "Strict capacity failed and lab overcommit was not recommended.",
                        )
                        return (
                            f"{self._format_plan_validation_failure(validation.errors, plan)}"
                            f"\n\nAI recommendation: {rationale or 'Use a smaller plan or free another lab.'}"
                        )
                    feedback = self._format_plan_validation_failure(validation.errors, plan)
                    ai_response = self.ai_engine.feed_tool_result(action, feedback)
                    continue

                self.approval_manager.request(plan)
                return f"__CONFIRM__:{self._format_plan_for_confirmation(plan)}"

            # Show tool execution in the UI
            self.ui.print_tool_call(action)

            # Execute the tool
            try:
                tool_result = self._handle_local_tool(action, parameters)
            except (TypeError, ValueError, RuntimeError) as exc:
                logger.error("Local tool %s failed: %s", action, exc)
                tool_result = f"Error: {exc}"
            if tool_result is None:
                logger.info(f"Executing action: {action} params={parameters}")
                tool_result = self._execute_action(action, parameters)
                self._record_deployment(action, parameters, tool_result)

            if action in {"get_sizing_recommendation", "propose_custom_topology"}:
                self.ai_engine.record_tool_observation(action, tool_result)
                return tool_result

            if self._is_failed_tool_result(tool_result):
                # _compose_failed_tool_response closes the pending tool call while
                # collecting the AI diagnosis.
                return self._compose_failed_tool_response(action, tool_result)

            tool_result_for_ai = self._prepare_tool_result_for_ai(action, tool_result)

            # Feed result back to AI for synthesis (closes the loop)
            self.ui.print_phase("analyzing", "Processing tool results...")
            ai_response = self.ai_engine.feed_tool_result(action, tool_result_for_ai)

        # Close a final native tool call before returning at the bounded loop limit.
        final_action = str(ai_response.get("action") or "tool")
        self.ai_engine.cancel_pending_tool_call(
            final_action,
            "Maximum tool reasoning rounds reached before execution",
        )
        return self._compose_user_facing_response(
            ai_response.get("message")
            or ai_response.get("content", "Reached maximum reasoning rounds."),
            ai_response.get("reasoning", ""),
        )

    def _build_lab_overcommit_plan(
        self,
        plan: ExecutionPlan,
        strict_errors: tuple[str, ...],
    ) -> ExecutionPlan | None:
        """Return the same plan under bounded lab policy, or None if ineligible."""
        if (
            plan.action
            not in {
                "deploy_microcloud",
                "rebuild_environment",
                "add_cluster_node",
                "scale_environment",
                "manage_dr_demo",
                "manage_cluster_manager",
            }
            or plan.topology is None
            or plan.capacity is None
            or not strict_errors
            or not any(error.startswith("Insufficient RAM:") for error in strict_errors)
            or any(
                not error.startswith(("Insufficient CPU:", "Insufficient RAM:"))
                for error in strict_errors
            )
            or not plan.capacity.allocations_complete
            or not plan.capacity.cpu_total
            or not plan.capacity.ram_total_mb
        ):
            return None

        capacity = plan.capacity
        topology = plan.topology
        overcommit_capacity = capacity.model_copy(
            update={
                "policy": LAB_OVERCOMMIT_POLICY,
                "cpu_available": max(
                    int(capacity.cpu_total * CPU_OVERCOMMIT_RATIO) - capacity.cpu_allocated,
                    0,
                ),
                "ram_available_mb": max(
                    int(capacity.ram_total_mb * RAM_OVERCOMMIT_RATIO) - capacity.ram_allocated_mb,
                    0,
                ),
            }
        )
        candidate = plan.model_copy(update={"capacity": overcommit_capacity})
        if not self.plan_validator.validate(candidate).valid:
            return None

        minimum_runtime_ram = max(
            MIN_OVERCOMMIT_RUNTIME_RAM_MB,
            topology.total_ram_mb // 4 + 4096,
        )
        if capacity.runtime_ram_available_mb < minimum_runtime_ram:
            return None
        return candidate

    @staticmethod
    def _format_overcommit_evidence(plan: ExecutionPlan, *, include_topology: bool = False) -> str:
        assert plan.topology is not None and plan.capacity is not None
        topology = plan.topology
        capacity = plan.capacity
        cpu_after = capacity.cpu_allocated + topology.total_cpu
        ram_after = capacity.ram_allocated_mb + topology.total_ram_mb
        lines = [topology.resource_summary()] if include_topology else []
        if capacity.cpu_total:
            lines.append(
                f"CPU: host {capacity.cpu_total} logical CPUs, active allocation "
                f"{capacity.cpu_allocated} vCPU, after plan {cpu_after} vCPU "
                f"({cpu_after / capacity.cpu_total:.2f}x; lab limit {CPU_OVERCOMMIT_RATIO:.2f}x)"
            )
        if capacity.ram_total_mb:
            lines.append(
                f"RAM: host {capacity.ram_total_mb / 1024:g} GiB, active allocation "
                f"{capacity.ram_allocated_mb / 1024:g} GiB, after plan "
                f"{ram_after / 1024:g} GiB ({ram_after / capacity.ram_total_mb:.2f}x; "
                f"fallback limit {RAM_OVERCOMMIT_RATIO:.2f}x)"
            )
            lines.append(f"Runtime MemAvailable: {capacity.runtime_ram_available_mb / 1024:g} GiB")
        lines.append(
            f"Remaining allocation budget: {capacity.cpu_available - topology.total_cpu} vCPU / "
            f"{(capacity.ram_available_mb - topology.total_ram_mb) / 1024:g} GiB RAM / "
            f"{capacity.storage_available_gib - topology.total_storage_gib} GiB storage"
        )
        if capacity.stopped_instances:
            completeness = (
                "known limits"
                if capacity.stopped_allocations_complete
                else "known limits only; some stopped limits are unknown"
            )
            lines.append(
                f"Stopped instances excluded: {capacity.stopped_instances} "
                f"({capacity.stopped_cpu_allocated} vCPU / "
                f"{capacity.stopped_ram_allocated_mb / 1024:g} GiB RAM, {completeness}). "
                "Recheck capacity before restarting them."
            )
        lines.append("Storage overcommit: disabled")
        return "\n".join(lines)

    @staticmethod
    def _uses_lab_overcommit(plan: ExecutionPlan) -> bool:
        if plan.topology is None or plan.capacity is None:
            return False
        capacity = plan.capacity
        return capacity.policy == LAB_OVERCOMMIT_POLICY or (
            capacity.cpu_total > 0
            and capacity.cpu_allocated + plan.topology.total_cpu > capacity.cpu_total
        )

    @staticmethod
    def _normalize_model_parameters(action: str, parameters: Any) -> Any:
        """Translate cross-tool unit/field aliases commonly emitted by local models."""
        if not isinstance(parameters, dict):
            return parameters
        normalized = dict(parameters)
        if action in {"deploy_microcloud", "rebuild_environment", "get_sizing_recommendation"}:
            if "node_count" in normalized and "nodes" not in normalized:
                normalized["nodes"] = normalized.pop("node_count")
            if "node_ram_gb" in normalized and "node_memory_mb" not in normalized:
                ram_gb = normalized.pop("node_ram_gb")
                if isinstance(ram_gb, int) and not isinstance(ram_gb, bool):
                    normalized["node_memory_mb"] = ram_gb * 1024
                else:
                    normalized["node_memory_mb"] = ram_gb
            if "root_disk_gb" in normalized and "root_disk_gib" not in normalized:
                normalized["root_disk_gib"] = normalized.pop("root_disk_gb")
            if "ceph_disk_gb" in normalized and "ceph_disk_gib" not in normalized:
                normalized["ceph_disk_gib"] = normalized.pop("ceph_disk_gb")
        elif action == "propose_custom_topology":
            if "nodes" in normalized and "node_count" not in normalized:
                normalized["node_count"] = normalized.pop("nodes")
            if "node_memory_mb" in normalized and "node_ram_gb" not in normalized:
                mem_mb = normalized.pop("node_memory_mb")
                if isinstance(mem_mb, int) and not isinstance(mem_mb, bool):
                    normalized["node_ram_gb"] = max(1, mem_mb // 1024)
                else:
                    normalized["node_ram_gb"] = mem_mb
            if "root_disk_gib" in normalized and "root_disk_gb" not in normalized:
                normalized["root_disk_gb"] = normalized.pop("root_disk_gib")
            if "ceph_disk_gib" in normalized and "ceph_disk_gb" not in normalized:
                normalized["ceph_disk_gb"] = normalized.pop("ceph_disk_gib")
        return normalized

    def _handle_pending_confirmation(self, user_message: str) -> str | None:
        """Handle approval, cancellation, questions, or conversational revisions on a pending plan."""
        pending = self.approval_manager.pending
        if pending is None:
            return None

        decision = classify_pending_plan_input(user_message)
        if decision == "reject":
            cancelled = self.approval_manager.cancel()
            action = cancelled.action if cancelled else pending.action
            self.ai_engine.cancel_pending_tool_call(action, "User rejected the pending plan")
            return f"Cancelled the pending {action.replace('_', ' ')} plan. Nothing was changed."

        if decision == "question":
            rendered_plan = self._format_plan_for_confirmation(pending)
            answer = self.ai_engine.answer_pending_plan_question(rendered_plan, user_message)
            prefix = f"{answer}\n\n" if answer else ""
            return f"__CONFIRM__:{prefix}{rendered_plan}"

        if decision == "revise":
            cancelled = self.approval_manager.cancel()
            prev_action = cancelled.action if cancelled else pending.action
            prev_params = cancelled.parameters if cancelled else pending.parameters
            self.ai_engine.cancel_pending_tool_call(
                prev_action,
                "User requested a plan revision before approval",
            )
            self._refresh_ai_environment_context()
            revision_prompt = (
                f"Revise the previous unapproved {prev_action} plan "
                f"(previous parameters: {json.dumps(prev_params, sort_keys=True)}). "
                f"User requested change: {user_message}"
            )
            ai_response = self.ai_engine.chat(revision_prompt)
            return self._run_agent_loop(user_message, ai_response)

        if decision != "approve":
            return (
                "__CONFIRM__:A plan is already awaiting approval.\n\n"
                f"{self._format_plan_for_confirmation(pending)}"
            )

        approved = self.approval_manager.consume(expected_digest=pending.digest)
        with self._infrastructure_lock():
            current_validation = self._revalidate_approved_plan(approved)
            if not current_validation.valid:
                reason = self._format_plan_validation_failure(current_validation.errors, approved)
                self.ai_engine.cancel_pending_tool_call(approved.action, reason)
                return (
                    "The host changed or could not be verified after this plan was prepared, "
                    "so execution was blocked.\n\n"
                    f"{reason}"
                )

            return self._execute_approved_plan(approved)

    @contextmanager
    def _infrastructure_lock(self) -> Iterator[None]:
        """Serialize live revalidation and execution under the scripts' shared lock."""
        lock_root = Path(
            (os.getenv("SNAP_USER_COMMON") if get_snap_root() is not None else None)
            or os.getenv("XDG_RUNTIME_DIR")
            or os.getenv("TMPDIR")
            or "/tmp"
        )
        lock_root.mkdir(parents=True, exist_ok=True)
        lock_path = lock_root / f"canonical-ai-lab-assistant-terraform-{os.getuid()}.lock"
        with lock_path.open("a+b") as lock_file:
            self.ui.print_ai_status("Waiting for the infrastructure operation lock...")
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            self._infrastructure_lock_fd = lock_file.fileno()
            try:
                yield
            finally:
                self._infrastructure_lock_fd = None
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _execute_approved_plan(self, plan: ExecutionPlan) -> str:
        """Execute one exact approved plan, then return the observation to the AI."""
        self.ui.print_tool_call(plan.action)
        logger.info(
            "Executing approved plan: action=%s plan_id=%s params=%s",
            plan.action,
            plan.short_id,
            plan.parameters,
        )
        tool_result = self._handle_local_tool(plan.action, plan.parameters)
        if tool_result is None:
            tool_result = self._execute_action(plan.action, plan.parameters)
            self._record_deployment(plan.action, plan.parameters, tool_result)

        self._invalidate_host_state()

        if self._is_failed_tool_result(tool_result):
            # _compose_failed_tool_response closes the pending tool call while
            # collecting the AI diagnosis.
            return self._compose_failed_tool_response(plan.action, tool_result)

        verification_result = self._verify_mutation_postconditions(plan)
        tool_result_for_ai = self._prepare_tool_result_for_ai(plan.action, tool_result)
        if verification_result:
            tool_result_for_ai = f"{verification_result}\n\n{tool_result_for_ai}"
        self.ui.print_phase("analyzing", "Verifying and explaining the result...")
        ai_response = self.ai_engine.feed_tool_result(plan.action, tool_result_for_ai)
        return self._run_agent_loop(
            f"Approved plan {plan.short_id} completed for {plan.action}",
            ai_response,
        )

    def _build_execution_plan(
        self,
        action: str,
        parameters: dict[str, Any],
        message: str,
        reasoning: str,
    ) -> ExecutionPlan:
        """Normalize an AI tool call into the exact plan shown and later executed."""
        resolved = dict(parameters)
        topology: TopologySpec | None = None
        capacity: CapacitySnapshot | None = None
        environment: EnvironmentSnapshot | None = None

        if action == "deploy_microcloud":
            state = self._collect_host_state(force=True)
            capacity = self._capacity_snapshot(state)
            resolved, topology = self._resolve_deployment_parameters(resolved, capacity)
        elif action == "reconcile_environment":
            environment = self._resolve_reconcile_plan(resolved)
            self._bind_state_guards(resolved, environment)
        elif action == "rebuild_environment":
            resolved, topology, capacity, environment = self._resolve_rebuild_plan(resolved)
            self._bind_state_guards(resolved, environment)
        elif action in {"add_cluster_node", "scale_environment"}:
            topology, environment = self._resolve_expansion_plan(action, resolved)
            state = self._collect_host_state(force=True)
            capacity = self._capacity_snapshot(state, environment.storage_pool)
            self._bind_state_guards(resolved, environment)
        elif action == "delete_environment":
            workspace = str(resolved.get("workspace", ""))
            if workspace != "all":
                environment = self._workspace_snapshot(workspace, target_nodes=0)
                self._bind_state_guards(resolved, environment)
        elif action == "manage_dr_demo" and resolved.get("action") == "deploy":
            state = self._collect_host_state(force=True)
            capacity = self._capacity_snapshot(state)
            resolved, topology = self._resolve_dr_demo_plan(resolved, capacity)
        elif action == "manage_cluster_manager" and resolved.get("action") == "deploy":
            state = self._collect_host_state(force=True)
            capacity = self._capacity_snapshot(state)
            topology = self._resolve_cluster_manager_topology()

        summary = self._compose_user_facing_response(message, reasoning)
        if not summary:
            summary = f"Execute {action.replace('_', ' ')}"

        return ExecutionPlan(
            action=action,
            parameters=resolved,
            summary=summary,
            topology=topology,
            capacity=capacity,
            environment=environment,
        )

    def _resolve_deployment_parameters(
        self,
        parameters: dict[str, Any],
        capacity: CapacitySnapshot,
    ) -> tuple[dict[str, Any], TopologySpec]:
        """Resolve every deployment resource field before validation and approval."""
        resolved = dict(parameters)
        prefix = str(resolved.get("user_prefix", "lab")).removesuffix("_microcloud")
        workspace = f"{prefix}_microcloud"
        if self.cluster_verifier.workspace_exists(workspace):
            resource_count = self.cluster_verifier.workspace_resource_count(workspace)
            if resource_count is None:
                raise ValueError(
                    f"Workspace '{workspace}' exists, but its Terraform state could not be read. "
                    "Refusing to guess whether a fresh deployment is safe."
                )
            if resource_count > 0:
                raise ValueError(
                    f"Workspace '{workspace}' already contains {resource_count} managed "
                    "resource(s). Use reconcile_environment to repair/resume it in place, "
                    "add_cluster_node/scale_environment to expand it, or rebuild_environment "
                    "to recreate it with a new topology."
                )

        nodes = int(resolved.get("nodes", 3))
        recommendation = self._size_topology(resolved, capacity)

        resolved.setdefault("scenario", "custom")
        resolved.setdefault("user_prefix", "lab")
        for name, value in recommendation.deployment_parameters().items():
            resolved.setdefault(name, value)
        resolved.pop("workload_description", None)
        resolved.pop("dataset_size_gib", None)
        resolved["storage_pool"] = capacity.storage_pool
        resolved["resource_namespace"] = self._resource_namespace(workspace)
        self._resolve_network_parameters(resolved, workspace, nodes)

        manifest = self._build_lxd_resource_manifest(
            workspace=workspace,
            storage_pool=capacity.storage_pool,
            nodes=nodes,
            ceph_disks_per_node=int(resolved["ceph_disks_per_node"]),
            local_disk_enabled=int(resolved["local_disk_gib"]) > 0,
            network_mode=str(resolved["network_mode"]),
            resource_namespace=str(resolved["resource_namespace"]),
        )
        conflicts = self.cluster_verifier.lxd_name_conflicts(manifest)
        if conflicts:
            details = ", ".join(conflicts)
            raise ValueError(
                "The requested prefix collides with existing unmanaged or orphaned "
                f"LXD resources in the default project: {details}. "
                "Choose a different user_prefix or remove only resources you own."
            )

        topology = TopologySpec(
            **{
                **recommendation.topology.model_dump(),
                "network_mode": resolved["network_mode"],
                "uplink_cidr": resolved.get("uplink_cidr"),
                "ovn_underlay_cidr": resolved.get("ovn_underlay_cidr"),
                "ceph_network_cidr": resolved.get("ceph_network_cidr"),
            }
        )
        return resolved, topology

    def _resolve_cluster_manager_topology(self) -> TopologySpec | None:
        """Return delta resources for Cluster Manager if its VM does not yet exist."""
        vm_exists = bool(
            self._run_host_cmd("lxc --project default info local:lab-cluster-manager 2>/dev/null")
        )
        if vm_exists:
            return None
        return TopologySpec(
            nodes=1,
            node_cpu=6,
            node_memory_mb=12 * 1024,
            root_disk_gib=70,
            ceph_disk_gib=10,
            ceph_disks_per_node=1,
        )

    def _resolve_dr_demo_plan(
        self,
        parameters: dict[str, Any],
        capacity: CapacitySnapshot,
    ) -> tuple[dict[str, Any], TopologySpec | None]:
        """Resolve per-node sizing and resource delta for the 2-site DR demo."""
        resolved = dict(parameters)
        with_cm = bool(resolved.get("with_cluster_manager", False))
        missing_sites = 0
        for ws in ("sitea_microcloud", "siteb_microcloud"):
            if not (
                self.cluster_verifier.workspace_exists(ws)
                and (self.cluster_verifier.workspace_resource_count(ws) or 0) > 0
            ):
                missing_sites += 1

        cm_needed = with_cm and self._resolve_cluster_manager_topology() is not None
        total_new_nodes = missing_sites * 3
        if total_new_nodes == 0:
            resolved["storage_pool"] = capacity.storage_pool
            return resolved, (self._resolve_cluster_manager_topology() if cm_needed else None)

        effective_capacity = capacity
        if cm_needed:
            effective_capacity = capacity.model_copy(
                update={
                    "cpu_available": max(capacity.cpu_available - 6, 0),
                    "ram_available_mb": max(capacity.ram_available_mb - 12 * 1024, 0),
                    "storage_available_gib": max(capacity.storage_available_gib - 80, 0),
                }
            )
        sizing = self.sizing_advisor.host_aware_size(
            host_state={
                "cpu_cores": effective_capacity.cpu_available,
                "ram_total_mb": effective_capacity.ram_available_mb,
                "storage_available_gib": effective_capacity.storage_available_gib,
            },
            nodes=total_new_nodes,
            profile="conservative",
            residual_capacity=True,
        )
        per_node = sizing.topology
        resolved.update(
            {
                "node_cpu": per_node.node_cpu,
                "node_memory_mb": per_node.node_memory_mb,
                "root_disk_gib": per_node.root_disk_gib,
                "ceph_disk_gib": per_node.ceph_disk_gib,
                "storage_pool": capacity.storage_pool,
            }
        )
        if cm_needed:
            # Represent combined budget check accurately against original capacity.
            extra_cpu_per_node = (6 + total_new_nodes - 1) // total_new_nodes
            extra_ram_per_node = ((12 * 1024) + total_new_nodes - 1) // total_new_nodes
            extra_root_per_node = (80 + total_new_nodes - 1) // total_new_nodes
            combined = per_node.model_copy(
                update={
                    "node_cpu": per_node.node_cpu + extra_cpu_per_node,
                    "node_memory_mb": per_node.node_memory_mb + extra_ram_per_node,
                    "root_disk_gib": per_node.root_disk_gib + extra_root_per_node,
                }
            )
            return resolved, combined
        return resolved, per_node

    def _size_topology(
        self,
        parameters: dict[str, Any],
        capacity: CapacitySnapshot,
    ) -> HostAwareSizing:
        return self.sizing_advisor.host_aware_size(
            host_state={
                "cpu_cores": capacity.cpu_available,
                "ram_total_mb": capacity.ram_available_mb,
                "storage_available_gib": capacity.storage_available_gib,
            },
            nodes=int(parameters.get("nodes", 3)),
            profile=self._tier_to_profile(
                parameters.get("sizing_tier"),
                str(parameters.get("workload_description", "")),
            ),
            residual_capacity=True,
            node_cpu=parameters.get("node_cpu"),
            node_memory_mb=parameters.get("node_memory_mb"),
            root_disk_gib=parameters.get("root_disk_gib"),
            ceph_disk_gib=parameters.get("ceph_disk_gib"),
            ceph_disks_per_node=int(parameters.get("ceph_disks_per_node", 1)),
            local_disk_gib=int(parameters.get("local_disk_gib", 0)),
            dataset_size_gib=parameters.get("dataset_size_gib"),
        )

    @staticmethod
    def _resource_namespace(workspace: str) -> str:
        return hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:8]

    @staticmethod
    def _build_lxd_resource_manifest(
        *,
        workspace: str,
        storage_pool: str,
        nodes: int,
        ceph_disks_per_node: int,
        local_disk_enabled: bool,
        network_mode: str,
        resource_namespace: str,
    ) -> LXDResourceManifest:
        prefix = workspace.replace("_", "-")
        networks = [f"ca-{resource_namespace}-up"]
        if network_mode == SEGREGATED_NETWORK_MODE:
            networks.extend((f"ca-{resource_namespace}-ov", f"ca-{resource_namespace}-ce"))
        volumes = [
            f"{prefix}-ceph-{node}-{disk}"
            for node in range(1, nodes + 1)
            for disk in range(1, ceph_disks_per_node + 1)
        ]
        if local_disk_enabled:
            volumes.extend(f"{prefix}-local-{node}" for node in range(1, nodes + 1))
        return LXDResourceManifest(
            workspace=workspace,
            resource_namespace=resource_namespace,
            storage_pool=storage_pool,
            profiles=(f"{prefix}-iac-base",),
            networks=tuple(networks),
            instances=tuple(f"{prefix}-node-{node}" for node in range(1, nodes + 1)),
            volumes=tuple(volumes),
        )

    def _resolve_network_parameters(
        self,
        resolved: dict[str, Any],
        workspace: str,
        nodes: int,
        *,
        occupied_override: list[ipaddress.IPv4Network] | None = None,
    ) -> None:
        """Resolve an exact, non-overlapping network geometry into the plan."""
        mode = str(resolved.get("network_mode", STANDARD_NETWORK_MODE)).strip().lower()
        resolved["network_mode"] = mode

        occupied = (
            list(occupied_override)
            if occupied_override is not None
            else self._occupied_ipv4_networks()
        )
        supplied_uplink = str(resolved.get("uplink_cidr", "") or "").strip()
        if supplied_uplink:
            uplink_network = self._validate_plane_cidr(supplied_uplink, 200 - 9, "uplink_cidr")
            self._reject_network_overlap(uplink_network, occupied, "OVN uplink")
        else:
            uplink_network = self._select_uplink_cidr(workspace, occupied)
        resolved["uplink_cidr"] = str(uplink_network)

        supplied_ovn = str(resolved.get("ovn_underlay_cidr", "") or "").strip()
        supplied_ceph = str(resolved.get("ceph_network_cidr", "") or "").strip()
        if mode == STANDARD_NETWORK_MODE:
            if supplied_ovn or supplied_ceph:
                raise ValueError(
                    "Dedicated plane CIDRs are only valid with fully-segregated-4nic mode"
                )
            resolved.pop("ovn_underlay_cidr", None)
            resolved.pop("ceph_network_cidr", None)
            return
        if mode != SEGREGATED_NETWORK_MODE:
            raise ValueError("network_mode must be standard-2nic or fully-segregated-4nic")

        # Reserve the per-lab uplink subnet as well as legacy tenant fallbacks.
        reserved = [
            *occupied,
            uplink_network,
            ipaddress.IPv4Network("192.168.250.0/24"),
            ipaddress.IPv4Network("10.250.1.0/24"),
        ]

        ovn_network = (
            self._validate_plane_cidr(supplied_ovn, nodes, "ovn_underlay_cidr")
            if supplied_ovn
            else None
        )
        ceph_network = (
            self._validate_plane_cidr(supplied_ceph, nodes, "ceph_network_cidr")
            if supplied_ceph
            else None
        )

        if ovn_network is not None:
            self._reject_network_overlap(ovn_network, reserved, "OVN underlay")
        if ceph_network is not None:
            self._reject_network_overlap(ceph_network, reserved, "Ceph")
        if ovn_network is not None and ceph_network is not None:
            if ovn_network.overlaps(ceph_network):
                raise ValueError("OVN underlay and Ceph network CIDRs must not overlap")
        else:
            ovn_network, ceph_network = self._select_plane_cidrs(
                workspace,
                nodes,
                reserved,
                ovn_network,
                ceph_network,
            )

        resolved["ovn_underlay_cidr"] = str(ovn_network)
        resolved["ceph_network_cidr"] = str(ceph_network)

    @staticmethod
    def _select_uplink_cidr(
        workspace: str,
        occupied: list[ipaddress.IPv4Network],
    ) -> ipaddress.IPv4Network:
        """Select a deterministic, collision-free /24 from 172.30.0.0/16 for OVN NAT uplink."""
        seed = int(hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:2], 16)
        for offset in range(256):
            slot = (seed + offset) % 256
            candidate = ipaddress.IPv4Network(f"172.30.{slot}.0/24")
            if not any(candidate.overlaps(existing) for existing in occupied):
                return candidate
        raise ValueError("No free /24 subnet available in the 172.30.0.0/16 OVN uplink pool")

    def _occupied_ipv4_networks(self) -> list[ipaddress.IPv4Network]:
        """Return host routes and assistant-managed plane CIDRs in one fast probe."""
        output = self._run_host_cmd(
            """{
                ip -o -4 route show table all 2>/dev/null |
                    awk '$1 != "default" {for (i=1; i<=NF; i++) if ($i ~ /^[0-9]+\\./ && $i ~ /\\//) {print $i; break}}'
                lxc network list --all-projects --format json 2>/dev/null | python3 -c '
import json, sys
try:
    for net in json.load(sys.stdin):
        cfg = net.get("config") or {}
        for k in ("ipv4.address", "ipv4.routes", "user.canonical-ai-lab-assistant.cidr", "user.lab-automation.cidr"):
            for part in str(cfg.get(k, "")).split(","):
                part = part.strip()
                if part and part != "none":
                    print(part)
except Exception:
    pass
'
            }""",
            timeout=20,
        )
        networks: list[ipaddress.IPv4Network] = []
        for token in output.split():
            try:
                network = ipaddress.ip_network(token, strict=False)
            except ValueError:
                continue
            if isinstance(network, ipaddress.IPv4Network) and network.prefixlen != 0:
                networks.append(network)
        return list(dict.fromkeys(networks))

    @staticmethod
    def _validate_plane_cidr(
        value: str,
        nodes: int,
        field_name: str,
    ) -> ipaddress.IPv4Network:
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be a valid network CIDR: {exc}") from exc
        if not isinstance(network, ipaddress.IPv4Network):
            raise ValueError(f"{field_name} must be an IPv4 network")
        if nodes + 9 >= network.num_addresses - 1:
            raise ValueError(f"{field_name} {network} has no usable address at offset {nodes + 9}")
        return network

    @staticmethod
    def _reject_network_overlap(
        candidate: ipaddress.IPv4Network,
        reserved: list[ipaddress.IPv4Network],
        label: str,
    ) -> None:
        for existing in reserved:
            if candidate.overlaps(existing):
                raise ValueError(f"{label} subnet {candidate} overlaps {existing}")

    def _select_plane_cidrs(
        self,
        workspace: str,
        nodes: int,
        reserved: list[ipaddress.IPv4Network],
        ovn_network: ipaddress.IPv4Network | None,
        ceph_network: ipaddress.IPv4Network | None,
    ) -> tuple[ipaddress.IPv4Network, ipaddress.IPv4Network]:
        """Select deterministic /24s, walking slots to avoid host collisions."""
        seed = int(hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:8], 16)
        candidate_bases = ((172, 28, 29), (10, 228, 229))

        for first_octet, ovn_second, ceph_second in candidate_bases:
            for attempt in range(240):
                slot = 10 + ((seed + attempt) % 240)
                candidate_ovn = ovn_network or ipaddress.IPv4Network(
                    f"{first_octet}.{ovn_second}.{slot}.0/24"
                )
                candidate_ceph = ceph_network or ipaddress.IPv4Network(
                    f"{first_octet}.{ceph_second}.{slot}.0/24"
                )
                self._validate_plane_cidr(str(candidate_ovn), nodes, "ovn_underlay_cidr")
                self._validate_plane_cidr(str(candidate_ceph), nodes, "ceph_network_cidr")
                if candidate_ovn.overlaps(candidate_ceph):
                    continue
                if any(
                    candidate_ovn.overlaps(existing) or candidate_ceph.overlaps(existing)
                    for existing in reserved
                ):
                    continue
                return candidate_ovn, candidate_ceph

        raise ValueError(
            "Could not select non-overlapping OVN underlay and Ceph subnets. "
            "Provide ovn_underlay_cidr and ceph_network_cidr explicitly."
        )

    def _resolve_expansion_topology(
        self,
        action: str,
        parameters: dict[str, Any],
    ) -> TopologySpec:
        """Return only the resource delta for callers that do not need state identity."""
        topology, _environment = self._resolve_expansion_plan(action, parameters)
        return topology

    def _resolve_expansion_plan(
        self,
        action: str,
        parameters: dict[str, Any],
    ) -> tuple[TopologySpec, EnvironmentSnapshot]:
        """Resolve resource delta and exact current-to-target workspace transition."""
        workspace = str(parameters.get("workspace", ""))
        spec = self.cluster_verifier.deployment_spec(workspace)
        if not spec:
            raise ValueError(
                f"Workspace '{workspace}' predates versioned deployment specs. "
                "Back up anything needed, delete that environment, then create it fresh "
                "with this version before using add/scale."
            )
        resource_namespace = str(spec.get("resource_namespace", ""))
        if not re.fullmatch(r"[0-9a-f]{8}", resource_namespace):
            raise ValueError(
                f"Workspace '{workspace}' predates collision-safe resource namespaces. "
                "It can be deleted safely, but add/scale requires a fresh deployment."
            )

        state = self.cluster_verifier.workspace_state(workspace)
        if not state:
            raise ValueError(f"Workspace '{workspace}' has no readable Terraform state identity")

        current_nodes = int(state.get("current_nodes", 0) or 0)
        spec_nodes = int(spec.get("node_count", 0) or 0)
        if current_nodes != spec_nodes:
            raise ValueError(
                f"Workspace '{workspace}' state is inconsistent: "
                f"node_names={current_nodes}, deployment_spec.node_count={spec_nodes}"
            )
        if action == "add_cluster_node":
            added_nodes = int(parameters.get("add_nodes", 1))
            target_nodes = current_nodes + added_nodes
        else:
            target_nodes = int(parameters.get("target_nodes", 0))
            added_nodes = target_nodes - current_nodes
            if added_nodes <= 0:
                raise ValueError(
                    f"Scale target must be greater than the current {current_nodes} nodes; "
                    "use reconcile_environment to repair in place or rebuild_environment to shrink"
                )

        if current_nodes + added_nodes > 50:
            raise ValueError(
                f"Expansion would create {current_nodes + added_nodes} nodes; "
                "the supported maximum is 50"
            )

        network_mode = spec.get("network_mode", STANDARD_NETWORK_MODE)
        uplink_cidr = spec.get("uplink_cidr") or None
        ovn_underlay_cidr = spec.get("ovn_underlay_cidr") or None
        ceph_network_cidr = spec.get("ceph_network_cidr") or None
        if network_mode == SEGREGATED_NETWORK_MODE:
            self._validate_plane_cidr(
                str(ovn_underlay_cidr or ""),
                target_nodes,
                "ovn_underlay_cidr",
            )
            self._validate_plane_cidr(
                str(ceph_network_cidr or ""),
                target_nodes,
                "ceph_network_cidr",
            )

        topology = TopologySpec(
            nodes=added_nodes,
            node_cpu=spec["node_cpu"],
            node_memory_mb=spec["node_memory_mb"],
            root_disk_gib=spec["root_disk_gib"],
            ceph_disk_gib=spec["ceph_disk_gib"],
            ceph_disks_per_node=spec["ceph_disks_per_node"],
            local_disk_gib=spec["local_disk_gib"],
            network_mode=network_mode,
            uplink_cidr=uplink_cidr,
            ovn_underlay_cidr=ovn_underlay_cidr,
            ceph_network_cidr=ceph_network_cidr,
        )
        environment = EnvironmentSnapshot(
            workspace=workspace,
            state_lineage=str(state["state_lineage"]),
            state_serial=int(state["state_serial"]),
            current_nodes=current_nodes,
            target_nodes=target_nodes,
            storage_pool=str(spec["lxd_storage_pool"]),
        )
        return topology, environment

    def _resolve_reconcile_plan(self, parameters: dict[str, Any]) -> EnvironmentSnapshot:
        """Resolve approval-bound state identity for an in-place repair/resume."""
        workspace = str(parameters.get("workspace", ""))
        if not workspace.endswith("_microcloud") and self.cluster_verifier.workspace_exists(
            f"{workspace}_microcloud"
        ):
            workspace = f"{workspace}_microcloud"
            parameters["workspace"] = workspace
        spec = self.cluster_verifier.deployment_spec(workspace)
        if not spec:
            raise ValueError(
                f"Workspace '{workspace}' predates versioned deployment specs and cannot "
                "be reconciled automatically."
            )
        state = self.cluster_verifier.workspace_state(workspace)
        if not state or not state.get("state_lineage"):
            raise ValueError(f"Workspace '{workspace}' has no readable Terraform state identity")
        spec_nodes = int(spec.get("node_count", 0) or 0)
        if spec_nodes < 3:
            raise ValueError(f"Workspace '{workspace}' has invalid saved node_count={spec_nodes}")
        return EnvironmentSnapshot(
            workspace=workspace,
            state_lineage=str(state["state_lineage"]),
            state_serial=int(state["state_serial"]),
            current_nodes=int(state.get("current_nodes", spec_nodes) or spec_nodes),
            target_nodes=spec_nodes,
            storage_pool=str(spec.get("lxd_storage_pool", "default")),
        )

    def _effective_capacity_for_rebuild(
        self,
        state: dict[str, Any],
        workspace: str,
        spec: dict[str, Any],
        policy: Literal["strict", "lab-overcommit"] = STRICT_CAPACITY_POLICY,
    ) -> CapacitySnapshot:
        """Credit resources currently held by the target workspace back into rebuild budget."""
        prefix = workspace.replace("_", "-")
        reclaimed_active_cpu = 0
        reclaimed_active_ram_mb = 0
        for env in state.get("environments") or []:
            if isinstance(env, dict) and env.get("name") == prefix:
                active_nodes = int(env.get("active_nodes", 0) or 0)
                node_cpu = int(env.get("node_cpu", 0) or 0)
                node_ram_mb = round(float(env.get("node_ram_gb", 0) or 0) * 1024)
                reclaimed_active_cpu = active_nodes * node_cpu
                reclaimed_active_ram_mb = active_nodes * node_ram_mb
                break

        old_nodes = int(spec.get("node_count", 0) or 0)
        old_root = int(spec.get("root_disk_gib", 0) or 0)
        old_ceph = int(spec.get("ceph_disk_gib", 0) or 0)
        old_osds = int(spec.get("ceph_disks_per_node", 1) or 1)
        old_local = int(spec.get("local_disk_gib", 0) or 0)
        reclaimed_storage_gib = old_nodes * (old_root + old_osds * old_ceph + old_local)

        adjusted_state = dict(state)
        adjusted_state["consumed_cpu"] = max(
            int(state.get("consumed_cpu", 0) or 0) - reclaimed_active_cpu, 0
        )
        adjusted_state["consumed_ram_mb"] = max(
            int(state.get("consumed_ram_mb", 0) or 0) - reclaimed_active_ram_mb, 0
        )
        adjusted_state["ram_available_mb"] = min(
            int(state.get("ram_total_mb", 0) or 0),
            int(state.get("ram_available_mb", 0) or 0) + reclaimed_active_ram_mb,
        )
        pool = str(spec.get("lxd_storage_pool") or state.get("primary_pool") or "default")
        if pool == state.get("primary_pool", "default"):
            adjusted_state["storage_available_gib"] = (
                int(state.get("storage_available_gib", 0) or 0) + reclaimed_storage_gib
            )
        return self._capacity_snapshot(adjusted_state, storage_pool=pool, policy=policy)

    def _occupied_ipv4_networks_excluding_workspace(
        self,
        workspace: str,
        spec: dict[str, Any],
    ) -> list[ipaddress.IPv4Network]:
        """Return occupied host/LXD networks, excluding subnets owned solely by `workspace`."""
        owned_tokens = {
            str(spec.get(key) or "").strip()
            for key in ("uplink_cidr", "ovn_underlay_cidr", "ceph_network_cidr")
            if spec.get(key)
        }
        owned_nets: list[ipaddress.IPv4Network] = []
        for token in owned_tokens:
            try:
                net = ipaddress.ip_network(token, strict=False)
                if isinstance(net, ipaddress.IPv4Network):
                    owned_nets.append(net)
            except ValueError:
                pass
        return [
            net
            for net in self._occupied_ipv4_networks()
            if not any(net == owned for owned in owned_nets)
        ]

    def _resolve_rebuild_plan(
        self,
        parameters: dict[str, Any],
    ) -> tuple[dict[str, Any], TopologySpec, CapacitySnapshot, EnvironmentSnapshot]:
        """Resolve teardown + fresh deployment geometry for an existing workspace."""
        resolved = dict(parameters)
        workspace = str(resolved.get("workspace", "")).strip()
        if not workspace.endswith("_microcloud") and self.cluster_verifier.workspace_exists(
            f"{workspace}_microcloud"
        ):
            workspace = f"{workspace}_microcloud"
            resolved["workspace"] = workspace

        nodes = int(resolved.get("nodes", 3))
        environment = self._workspace_snapshot(workspace, target_nodes=nodes)
        spec = self.cluster_verifier.deployment_spec(workspace) or {}
        prefix = str(spec.get("user_prefix") or workspace.removesuffix("_microcloud") or "lab")
        resolved["user_prefix"] = prefix
        resolved.setdefault("scenario", "custom")

        state = self._collect_host_state(force=True)
        capacity = self._effective_capacity_for_rebuild(state, workspace, spec)
        recommendation = self._size_topology(resolved, capacity)
        for name, value in recommendation.deployment_parameters().items():
            resolved.setdefault(name, value)
        resolved.pop("workload_description", None)
        resolved.pop("dataset_size_gib", None)
        resolved["storage_pool"] = capacity.storage_pool
        resolved["resource_namespace"] = self._resource_namespace(workspace)

        occupied = self._occupied_ipv4_networks_excluding_workspace(workspace, spec)
        self._resolve_network_parameters(resolved, workspace, nodes, occupied_override=occupied)

        topology = TopologySpec(
            **{
                **recommendation.topology.model_dump(),
                "network_mode": resolved["network_mode"],
                "uplink_cidr": resolved.get("uplink_cidr"),
                "ovn_underlay_cidr": resolved.get("ovn_underlay_cidr"),
                "ceph_network_cidr": resolved.get("ceph_network_cidr"),
            }
        )
        return resolved, topology, capacity, environment

    def _workspace_snapshot(self, workspace: str, target_nodes: int) -> EnvironmentSnapshot:
        """Read exact workspace identity for a destructive lifecycle plan."""
        if not self.cluster_verifier.workspace_exists(workspace):
            raise ValueError(f"Workspace '{workspace}' does not exist")
        state = self.cluster_verifier.workspace_state(workspace)
        if not state or not state.get("state_lineage"):
            raise ValueError(f"Workspace '{workspace}' has no readable Terraform state identity")
        return EnvironmentSnapshot(
            workspace=workspace,
            state_lineage=str(state["state_lineage"]),
            state_serial=int(state["state_serial"]),
            current_nodes=int(state["current_nodes"]),
            target_nodes=target_nodes,
            storage_pool=str(state.get("storage_pool", "unknown")),
        )

    @staticmethod
    def _bind_state_guards(
        parameters: dict[str, Any],
        environment: EnvironmentSnapshot,
    ) -> None:
        """Pass approval-bound state identity into the executing script."""
        parameters.update(
            {
                "expected_state_lineage": environment.state_lineage,
                "expected_state_serial": environment.state_serial,
                "expected_current_nodes": environment.current_nodes,
                "expected_target_nodes": environment.target_nodes,
            }
        )

    def _capacity_snapshot(
        self,
        state: dict[str, Any],
        storage_pool: str | None = None,
        policy: Literal["strict", "lab-overcommit"] = STRICT_CAPACITY_POLICY,
    ) -> CapacitySnapshot:
        """Calculate strict or bounded lab-overcommit residual capacity."""
        cpu_total = int(state.get("cpu_cores", 0) or 0)
        consumed_cpu = int(state.get("consumed_cpu", 0) or 0)

        ram_total_mb = int(state.get("ram_total_mb", 0) or 0)
        runtime_available_mb = int(state.get("ram_available_mb", 0) or 0)
        consumed_ram_mb = int(state.get("consumed_ram_mb", 0) or 0)

        cpu_available = max(int(cpu_total * CPU_OVERCOMMIT_RATIO) - consumed_cpu, 0)
        if policy == LAB_OVERCOMMIT_POLICY:
            ram_available_mb = max(
                int(ram_total_mb * RAM_OVERCOMMIT_RATIO) - consumed_ram_mb,
                0,
            )
        else:
            policy = STRICT_CAPACITY_POLICY
            ram_reserved_mb = max(ram_total_mb // 5, 4096) if ram_total_mb else 0
            allocation_available_mb = max(
                ram_total_mb - consumed_ram_mb - ram_reserved_mb,
                0,
            )
            ram_available_mb = min(
                max(runtime_available_mb - ram_reserved_mb, 0),
                allocation_available_mb,
            )

        state_pool = state.get("primary_pool")
        selected_pool = storage_pool or str(state_pool or "default")
        if state_pool is None or selected_pool == state_pool:
            storage_free = int(state.get("storage_available_gib", 0) or 0)
        else:
            storage_free = self._get_pool_available_gib(selected_pool)
        storage_available = max(storage_free - 20, 0)

        return CapacitySnapshot(
            cpu_available=cpu_available,
            ram_available_mb=ram_available_mb,
            storage_available_gib=storage_available,
            storage_pool=selected_pool,
            policy=policy,
            cpu_total=cpu_total,
            cpu_allocated=consumed_cpu,
            ram_total_mb=ram_total_mb,
            ram_allocated_mb=consumed_ram_mb,
            runtime_ram_available_mb=runtime_available_mb,
            allocations_complete=bool(state.get("allocations_complete", True)),
            stopped_instances=int(state.get("stopped_instances", 0)),
            stopped_cpu_allocated=int(state.get("stopped_cpu", 0)),
            stopped_ram_allocated_mb=int(state.get("stopped_ram_mb", 0)),
            stopped_allocations_complete=bool(state.get("stopped_allocations_complete", True)),
        )

    def _revalidate_approved_plan(self, plan: ExecutionPlan):
        """Re-check identity, geometry, and live capacity immediately before execution."""
        if plan.environment is not None:
            try:
                current_environment = self._workspace_snapshot(
                    plan.environment.workspace,
                    target_nodes=plan.environment.target_nodes,
                )
            except ValueError as exc:
                return PlanValidation(valid=False, errors=(str(exc),))
            if current_environment != plan.environment:
                return PlanValidation(
                    valid=False,
                    errors=(
                        "The target workspace state identity or node count changed after "
                        "this plan was prepared; prepare and approve a new plan.",
                    ),
                )

        if plan.topology is None:
            return self.plan_validator.validate(plan)

        if plan.action == "deploy_microcloud":
            prefix = str(plan.parameters.get("user_prefix", "lab")).removesuffix("_microcloud")
            workspace = f"{prefix}_microcloud"
            if self.cluster_verifier.workspace_exists(workspace):
                resource_count = self.cluster_verifier.workspace_resource_count(workspace)
                if resource_count is None or resource_count > 0:
                    return PlanValidation(
                        valid=False,
                        errors=(
                            f"Workspace '{workspace}' gained resources or became unreadable "
                            "after this plan was prepared.",
                        ),
                    )
            occupied_now = self._occupied_ipv4_networks()
            if plan.topology.uplink_cidr:
                try:
                    uplink_net = ipaddress.ip_network(plan.topology.uplink_cidr, strict=True)
                    assert isinstance(uplink_net, ipaddress.IPv4Network)
                    self._reject_network_overlap(uplink_net, occupied_now, "OVN uplink")
                except ValueError as exc:
                    return PlanValidation(
                        valid=False,
                        errors=(f"OVN uplink subnet availability changed after approval: {exc}",),
                    )
            if plan.topology.network_mode == SEGREGATED_NETWORK_MODE:
                try:
                    ovn_network = self._validate_plane_cidr(
                        str(plan.topology.ovn_underlay_cidr or ""),
                        plan.topology.nodes,
                        "ovn_underlay_cidr",
                    )
                    ceph_network = self._validate_plane_cidr(
                        str(plan.topology.ceph_network_cidr or ""),
                        plan.topology.nodes,
                        "ceph_network_cidr",
                    )
                    occupied = [
                        *occupied_now,
                        ipaddress.IPv4Network("192.168.250.0/24"),
                        ipaddress.IPv4Network("10.250.1.0/24"),
                    ]
                    if plan.topology.uplink_cidr:
                        occupied.append(
                            ipaddress.IPv4Network(plan.topology.uplink_cidr, strict=True)  # type: ignore[arg-type]
                        )
                    self._reject_network_overlap(ovn_network, occupied, "OVN underlay")
                    self._reject_network_overlap(ceph_network, occupied, "Ceph")
                except ValueError as exc:
                    return PlanValidation(
                        valid=False,
                        errors=(f"Dedicated network availability changed after approval: {exc}",),
                    )
            manifest = self._build_lxd_resource_manifest(
                workspace=workspace,
                storage_pool=(
                    plan.capacity.storage_pool if plan.capacity is not None else "default"
                ),
                nodes=plan.topology.nodes,
                ceph_disks_per_node=plan.topology.ceph_disks_per_node,
                local_disk_enabled=plan.topology.local_disk_gib > 0,
                network_mode=plan.topology.network_mode,
                resource_namespace=str(plan.parameters.get("resource_namespace", "")),
            )
            try:
                conflicts = self.cluster_verifier.lxd_name_conflicts(manifest)
            except RuntimeError as exc:
                return PlanValidation(valid=False, errors=(str(exc),))
            if conflicts:
                return PlanValidation(
                    valid=False,
                    errors=(
                        "LXD resource names became unavailable after approval: "
                        + ", ".join(conflicts),
                    ),
                )

        if plan.action in {"add_cluster_node", "scale_environment"}:
            try:
                current_topology, current_environment = self._resolve_expansion_plan(
                    plan.action,
                    plan.parameters,
                )
            except ValueError as exc:
                return PlanValidation(valid=False, errors=(str(exc),))
            if current_topology != plan.topology or current_environment != plan.environment:
                return PlanValidation(
                    valid=False,
                    errors=(
                        "The target workspace geometry changed after this plan was prepared; "
                        "prepare and approve a new plan.",
                    ),
                )
        storage_pool = plan.capacity.storage_pool if plan.capacity else None
        policy = plan.capacity.policy if plan.capacity is not None else STRICT_CAPACITY_POLICY
        try:
            current_state = self._collect_host_state(force=True)
            if plan.action == "rebuild_environment" and plan.environment is not None:
                rebuild_spec = self.cluster_verifier.deployment_spec(plan.environment.workspace) or {}
                rebuilt_cap = self._effective_capacity_for_rebuild(
                    current_state,
                    plan.environment.workspace,
                    rebuild_spec,
                    policy=policy,
                )
                current_plan = plan.model_copy(update={"capacity": rebuilt_cap})
            else:
                current_plan = plan.model_copy(
                    update={
                        "capacity": self._capacity_snapshot(
                            current_state,
                            storage_pool,
                            policy=policy,
                        )
                    }
                )
        except RuntimeError as exc:
            return PlanValidation(
                valid=False,
                errors=(f"Live capacity could not be revalidated: {exc}",),
            )
        if (
            (self._uses_lab_overcommit(plan) or self._uses_lab_overcommit(current_plan))
            and plan.capacity is not None
            and current_plan.capacity is not None
            and plan.topology is not None
        ):
            if (
                current_plan.capacity.cpu_allocated != plan.capacity.cpu_allocated
                or current_plan.capacity.ram_allocated_mb != plan.capacity.ram_allocated_mb
                or current_plan.capacity.cpu_total != plan.capacity.cpu_total
                or current_plan.capacity.ram_total_mb != plan.capacity.ram_total_mb
            ):
                return PlanValidation(
                    valid=False,
                    errors=(
                        "Host logical CPU, physical RAM, or active allocations changed after the "
                        "overcommit plan was prepared.",
                    ),
                )
            minimum_runtime_ram = max(
                MIN_OVERCOMMIT_RUNTIME_RAM_MB, plan.topology.total_ram_mb // 4 + 4096
            )
            if policy == LAB_OVERCOMMIT_POLICY and (
                not current_plan.capacity.allocations_complete
                or current_plan.capacity.runtime_ram_available_mb < minimum_runtime_ram
            ):
                return PlanValidation(
                    valid=False,
                    errors=(
                        "Runtime RAM headroom or LXD allocation visibility is no "
                        "longer sufficient for overcommit.",
                    ),
                )
        return self.plan_validator.validate(current_plan)

    def _format_plan_for_confirmation(self, plan: ExecutionPlan) -> str:
        """Render the exact immutable plan the user is being asked to approve."""
        lines = [plan.summary, "", f"Plan ID: {plan.short_id}", f"Action: {plan.action}"]
        workspace = str(plan.parameters.get("workspace", "")).strip()
        if plan.action == "deploy_microcloud":
            prefix = str(plan.parameters.get("user_prefix", "lab")).removesuffix("_microcloud")
            workspace = f"{prefix}_microcloud"
        if workspace:
            lines.append(f"Environment: {workspace}")
        if plan.environment is not None:
            environment = plan.environment
            lines.extend(
                [
                    "State identity: "
                    f"lineage={environment.state_lineage[:12]}... / "
                    f"serial={environment.state_serial}",
                    f"Node transition: {environment.current_nodes} -> {environment.target_nodes}",
                    f"Storage pool: {environment.storage_pool}",
                ]
            )

        if plan.topology is not None:
            topology = plan.topology
            node_label = "Nodes"
            if plan.action in {"add_cluster_node", "scale_environment"}:
                node_label = "New nodes (resource delta)"
            lines.append(topology.resource_summary(node_label))
            lines.append(
                f"Network layout: {topology.network_mode}"
                + (f" / OVN uplink {topology.uplink_cidr}" if topology.uplink_cidr else "")
                + (
                    f" / OVN underlay {topology.ovn_underlay_cidr}"
                    f" / Ceph {topology.ceph_network_cidr}"
                    if topology.network_mode == SEGREGATED_NETWORK_MODE
                    else ""
                )
            )
        if plan.topology is not None and plan.capacity is not None:
            lines.extend(["", self._format_overcommit_evidence(plan)])
        if self._uses_lab_overcommit(plan):
            lines.extend(["", "OVERCOMMIT WARNING"])
            if (
                plan.capacity is not None
                and plan.topology is not None
                and plan.capacity.cpu_allocated + plan.topology.total_cpu > plan.capacity.cpu_total
            ):
                lines.append(
                    "CPU allocation exceeds host logical CPUs. Simultaneous load can degrade "
                    "VM latency and Ceph throughput; shared-host benchmarks are not isolated."
                )
            if plan.capacity is not None and plan.capacity.policy == LAB_OVERCOMMIT_POLICY:
                lines.append(
                    "RAM uses the bounded lab fallback instead of the normal host reserve. "
                    "Simultaneous peak memory use can cause swapping or OOM."
                )
        lines.extend(f"Warning: {warning}" for warning in plan.warnings)
        if plan.capacity is not None and plan.environment is None:
            lines.append(f"Storage pool: {plan.capacity.storage_pool}")
        visible_params = ", ".join(
            f"{key}={value}" for key, value in sorted(plan.parameters.items())
        )
        if visible_params:
            lines.append(f"Exact parameters: {visible_params}")
        confirmation = (
            "Approve this exact overcommit risk-bound plan?"
            if self._uses_lab_overcommit(plan)
            else "Approve this exact plan?"
        )
        lines.extend(["", confirmation])
        return "\n".join(lines)

    def _build_capacity_recovery_hints(self, plan: ExecutionPlan | None) -> list[str]:
        """Compute deterministic fallback options when a plan exceeds current budgets."""
        if plan is None or plan.capacity is None:
            return []
        capacity = plan.capacity
        hints: list[str] = []

        if (
            capacity.allocations_complete
            and capacity.cpu_available >= 6
            and capacity.ram_available_mb >= 3 * 4096
            and capacity.storage_available_gib >= 3 * 30
        ):
            try:
                feasible = self.sizing_advisor.host_aware_size(
                    {
                        "cpu_cores": capacity.cpu_available,
                        "ram_total_mb": capacity.ram_available_mb,
                        "storage_available_gib": capacity.storage_available_gib,
                    },
                    nodes=3,
                    profile="balanced",
                    residual_capacity=True,
                )
                if feasible.fits_host():
                    t = feasible.topology
                    hints.append(
                        "Largest 3-node cluster that fits right now without stopping anything: "
                        f"nodes=3, node_cpu={t.node_cpu}, node_memory_mb={t.node_memory_mb} "
                        f"({t.node_memory_mb / 1024:g} GiB), root_disk_gib={t.root_disk_gib}, "
                        f"ceph_disk_gib={t.ceph_disk_gib}."
                    )
            except ValueError:
                pass

        cached_envs = (self._host_state_cache or {}).get("environments") or []
        stoppable = [
            env
            for env in cached_envs
            if isinstance(env, dict) and int(env.get("active_nodes", 0) or 0) > 0
        ]
        for env in stoppable[:3]:
            name = str(env.get("name", "")).replace("-", "_")
            hints.append(
                f"Active environment '{name}' can be stopped temporarily via "
                f"manage_environment_power(workspace='{name}', action='stop') to free "
                f"~{env.get('total_cpu', 0)} vCPU and ~{env.get('total_ram_gb', 0):g} GiB RAM."
            )
        return hints

    def _format_plan_validation_failure(
        self,
        errors: tuple[str, ...],
        plan: ExecutionPlan | None = None,
    ) -> str:
        details = "\n".join(f"- {error}" for error in errors)
        hints = self._build_capacity_recovery_hints(plan)
        hint_block = ""
        if hints:
            hint_lines = "\n".join(f"- {item}" for item in hints)
            hint_block = f"\nDeterministic recovery options:\n{hint_lines}\n"
        return (
            "Error: the proposed plan was rejected by deterministic validation:\n"
            f"{details}\n"
            f"{hint_block}"
            "Revise the parameters to satisfy these exact limits and call the same tool "
            "immediately. Do not ask for informal confirmation; the orchestrator will "
            "display and approve the corrected exact plan."
        )

    def _invalidate_host_state(self) -> None:
        self._host_state_cache = None
        self._host_state_cache_ts = 0.0

    def _verify_mutation_postconditions(self, plan: ExecutionPlan) -> str:
        """Return structured evidence after operations that should form a cluster."""
        if plan.action not in {
            "deploy_microcloud",
            "reconcile_environment",
            "rebuild_environment",
            "add_cluster_node",
            "scale_environment",
        }:
            return ""

        if plan.action == "deploy_microcloud":
            prefix = str(plan.parameters.get("user_prefix", "lab")).removesuffix("_microcloud")
            workspace = f"{prefix}_microcloud"
        else:
            workspace = str(plan.parameters.get("workspace", ""))

        expected_nodes = None
        if plan.action in {"deploy_microcloud", "rebuild_environment"} and plan.topology is not None:
            expected_nodes = plan.topology.nodes
        if plan.environment is not None:
            expected_nodes = plan.environment.target_nodes
        expected_osds = None
        if expected_nodes is not None and plan.topology is not None:
            expected_osds = expected_nodes * plan.topology.ceph_disks_per_node
        report = self.cluster_verifier.verify(
            workspace,
            expected_nodes=expected_nodes,
            expected_osds=expected_osds,
        )
        return (
            f"POSTCONDITION STATUS: {report.status}\n"
            "The script finished, but only this report determines whether the "
            "requested cluster state was achieved.\n"
            f"{report.as_tool_result()}"
        )

    def _refresh_ai_environment_context(self) -> None:
        """Push a fresh host-grounded context snapshot into the AI engine.

        Failures here must never block the chat, so we degrade silently.
        """
        try:
            state = self._collect_host_state()
            self.ai_engine.set_environment_context(self._format_host_state_for_prompt(state))
        except Exception as exc:
            logger.debug(f"Could not refresh environment context: {exc}")

    def _is_failed_tool_result(self, tool_result: str) -> bool:
        """Detect hard failures from script-backed tools."""
        if not tool_result:
            return False
        return (
            tool_result.startswith("Script failed")
            or tool_result.startswith("Error:")
            or "Traceback" in tool_result
        )

    def _compose_failed_tool_response(self, action: str, tool_result: str) -> str:
        """Return a deterministic failure summary so we never imply background work continues.

        The deterministic text is authoritative. An AI root-cause analysis is
        appended when available, because explaining a failed MicroCloud run is
        where the model adds the most value.
        """
        summary = self._truncate_text(tool_result.strip(), 1200)
        if action in (
            "deploy_microcloud",
            "reconcile_environment",
            "rebuild_environment",
            "delete_environment",
            "scale_environment",
            "add_cluster_node",
            "verify_cluster_health",
        ):
            response = (
                f"{action.replace('_', ' ').capitalize()} failed. No background work is running.\n\n"
                f"Last error:\n{summary}"
            )
        else:
            response = f"Operation failed.\n\nLast error:\n{summary}"

        diagnosis = self._diagnose_failure(action, tool_result)
        if diagnosis:
            response += f"\n\nAI analysis:\n{diagnosis}"
        return response

    def _diagnose_failure(self, action: str, tool_result: str) -> str:
        """Best-effort AI root-cause analysis; never blocks the failure report."""
        try:
            evidence = self._bound_failure_evidence(tool_result)
            self.ui.print_phase("analyzing", "Diagnosing the failure...")
            return self.ai_engine.diagnose_tool_failure(action, evidence)
        except Exception as exc:
            logger.debug(f"Could not diagnose failure for {action}: {exc}")
            return ""

    _FAILURE_EVIDENCE_CHARS = 4000

    def _bound_failure_evidence(self, tool_result: str) -> str:
        """Keep failure evidence small enough to be safe for the model context.

        A failed deployment can emit very large Ansible output. Errors normally
        surface at the end of a run, so the tail is weighted more heavily than
        the head.
        """
        text = (tool_result or "").strip()
        if len(text) <= self._FAILURE_EVIDENCE_CHARS:
            return text
        head_chars = self._FAILURE_EVIDENCE_CHARS // 3
        tail_chars = self._FAILURE_EVIDENCE_CHARS - head_chars
        return (
            f"(evidence truncated for context safety; original length {len(text)} chars)\n"
            f"Head:\n{text[:head_chars]}\n\n"
            f"Tail:\n{text[-tail_chars:]}"
        )

    def _resolve_tool_action(
        self,
        action: str | None,
        message: str,
        reasoning: str,
        parameters: dict[str, Any],
        user_input: str,
    ) -> str | None:
        """Normalize generic tool labels back to a concrete tool name when possible.

        Only the user's own words are searched. The model's message and reasoning
        are excluded on purpose: an incidental word like "remove" inside its
        explanation must never be enough to select a destructive operation.
        """
        known_tools = {
            tool["name"] for tool in get_tool_definitions().get("tools", []) if tool.get("name")
        }
        if action in known_tools:
            return action

        text = (user_input or "").lower()

        # Ordered from most specific to least so that, for example, "add nodes"
        # is not swallowed by the broader scale rule.
        if any(
            keyword in text
            for keyword in ("preflight", "pre-flight", "readiness", "ready to deploy")
        ):
            return "run_preflight_check"
        if any(
            keyword in text
            for keyword in ("dr demo", "disaster recovery", "2-site", "two-site", "failover demo")
        ):
            return "manage_dr_demo"
        if "cluster manager" in text:
            return "manage_cluster_manager"
        if any(
            keyword in text for keyword in ("package cache", "snap cache", "apt cache", "warm cache")
        ):
            return "manage_package_cache"
        if any(
            keyword in text for keyword in ("stop ", "start ", "power off", "power on")
        ) and any(
            keyword in text
            for keyword in ("lab", "environment", "cluster", "microcloud", "all", "_microcloud")
        ):
            return "manage_environment_power"
        if any(
            keyword in text
            for keyword in ("reconcile", "repair", "resume", "fix cluster", "complete setup")
        ):
            return "reconcile_environment"
        if any(
            keyword in text
            for keyword in ("rebuild", "recreate", "shrink", "downscale", "fewer nodes")
        ):
            return "rebuild_environment"
        if any(
            keyword in text
            for keyword in ("add node", "add nodes", "join node", "join nodes", "expand cluster")
        ):
            return "add_cluster_node"
        if any(
            keyword in text
            for keyword in (
                "scale",
                "resize",
                "increase nodes",
                "more nodes",
                "re-deploy",
                "redeploy",
            )
        ):
            return "scale_environment"
        if any(keyword in text for keyword in ("list", "show", "enumerate")) and any(
            keyword in text for keyword in ("lab", "environment", "environments", "labs")
        ):
            return "list_environments"
        if any(keyword in text for keyword in ("health", "status", "check", "verify")):
            return "verify_cluster_health"
        if any(
            keyword in text for keyword in ("delete", "cleanup", "clean up", "destroy", "remove")
        ):
            return "delete_environment"

        # Deliberately no destructive default: an unrecognised action with a
        # workspace parameter is ambiguous, and guessing "delete" from ambiguity
        # is never the safe choice.
        return None

    def _compose_user_facing_response(self, message: str, reasoning: str) -> str:
        """Build a concise, readable assistant response for terminal UX."""
        clean_message = self._normalize_assistant_text(message)
        clean_reasoning = self._normalize_assistant_text(reasoning)

        if clean_message:
            return clean_message

        if clean_reasoning:
            # Keep reasoning as a short fallback when message is missing.
            short_reasoning = self._truncate_text(clean_reasoning, 320)
            return f"Plan: {short_reasoning}"

        return "I received an empty response from the inference backend. Please retry your request."

    def _normalize_assistant_text(self, text: str) -> str:
        """Remove noisy fragments and repeated blocks from model output."""
        if not text:
            return ""

        cleaned = text.replace("\r\n", "\n").strip()
        cleaned = re.sub(r"<tool_code>\s*\{.*?\}\s*</tool_code>", "", cleaned, flags=re.DOTALL)
        cleaned = re.sub(r"```(?:json)?\s*", "", cleaned)
        cleaned = cleaned.replace("```", "")
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

        # Remove immediate duplicate paragraphs that frequently appear with local models.
        blocks = [b.strip() for b in re.split(r"\n\s*\n", cleaned) if b.strip()]
        deduped: list[str] = []
        seen_recent: list[str] = []
        for block in blocks:
            key = re.sub(r"\s+", " ", block.lower()).strip()
            if key in seen_recent:
                continue
            deduped.append(block)
            seen_recent.append(key)
            if len(seen_recent) > 12:
                # Keep memory bounded and focus on near-duplicates.
                seen_recent = seen_recent[-8:]

        return "\n\n".join(deduped).strip()

    def _format_for_terminal(self, text: str) -> str:
        """Render readable terminal output with wrapped text and aligned tables."""
        if not text:
            return ""

        rendered = self._render_markdown_tables(text)

        output_lines: list[str] = []
        in_table = False
        for raw_line in rendered.splitlines():
            line = self._strip_markdown_noise(raw_line.rstrip())
            if line.startswith("+") and line.endswith("+"):
                in_table = True
                output_lines.append(line)
                continue
            if in_table and line.startswith("|") and line.endswith("|"):
                output_lines.append(line)
                continue
            if in_table and line.strip() == "":
                in_table = False
                output_lines.append("")
                continue
            if in_table and not (line.startswith("|") and line.endswith("|")):
                in_table = False

            if not line:
                output_lines.append("")
                continue

            if self._is_list_line(line):
                output_lines.append(textwrap.fill(line, width=UI_WIDTH, subsequent_indent="  "))
            else:
                output_lines.append(textwrap.fill(line, width=UI_WIDTH))

        compacted = self._compact_blank_lines(output_lines)
        return "\n".join(compacted).strip()

    def _truncate_text(self, text: str, max_chars: int) -> str:
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 3].rstrip() + "..."

    def _print_assistant_response(self, response: str) -> None:
        """Print the final assistant response with the rich UI."""
        if not response:
            self.ui.print_ai_response("")
            return

        # Handle confirmation flow
        if response.startswith("__CONFIRM__:"):
            parts = response[len("__CONFIRM__:") :].rsplit("\n\n", 1)
            message = parts[0] if len(parts) > 1 else ""
            prompt = parts[-1] if parts else "Shall I proceed?"
            self.ui.print_confirmation_prompt(message, prompt)
            return

        cleaned = self._normalize_assistant_text(response)
        if not cleaned:
            self.ui.print_ai_response("")
            return

        cleaned = self._truncate_for_display(cleaned)
        formatted = self._format_for_terminal(cleaned)
        self.ui.print_ai_response(formatted)

    def _print_section_header(self, title: str) -> None:
        """Legacy header — now delegates to UI phase display."""
        self.ui.print_phase("executing", title)

    def _print_section_footer(self) -> None:
        pass

    def _strip_markdown_noise(self, line: str) -> str:
        """Remove visual markdown artifacts that hurt terminal readability."""
        line = re.sub(r"^\s*#{1,6}\s*", "", line)
        line = line.replace("**", "")
        line = line.replace("__", "")
        line = line.replace("`", "")
        return line

    def _is_list_line(self, line: str) -> bool:
        stripped = line.lstrip()
        return bool(re.match(r"^(-|\*|\d+\.)\s+", stripped))

    def _compact_blank_lines(self, lines: list[str]) -> list[str]:
        compacted: list[str] = []
        blank_streak = 0
        for line in lines:
            if line.strip() == "":
                blank_streak += 1
                if blank_streak > 1:
                    continue
            else:
                blank_streak = 0
            compacted.append(line)
        return compacted

    def _truncate_for_display(self, text: str) -> str:
        """Keep terminal output scannable by trimming very long responses."""
        max_lines = 36
        lines = text.splitlines()
        if len(lines) <= max_lines:
            return text

        kept = lines[:max_lines]
        kept.append("")
        kept.append("[Output shortened for readability. Ask: 'give me full details' if needed.]")
        return "\n".join(kept)

    def _render_markdown_tables(self, text: str) -> str:
        """Convert markdown tables to aligned ASCII tables for terminal display."""
        lines = text.splitlines()
        rendered: list[str] = []
        idx = 0

        while idx < len(lines):
            if "|" not in lines[idx]:
                rendered.append(lines[idx])
                idx += 1
                continue

            start = idx
            while idx < len(lines) and "|" in lines[idx]:
                idx += 1

            block = lines[start:idx]
            if self._looks_like_markdown_table(block):
                rendered.append(self._render_markdown_table_block(block))
            else:
                rendered.extend(block)

        return "\n".join(rendered)

    def _looks_like_markdown_table(self, lines: list[str]) -> bool:
        if len(lines) < 2:
            return False
        separator = lines[1].strip()
        return bool(re.match(r"^\|?\s*[:\-\|\s]+\|?\s*$", separator))

    def _render_markdown_table_block(self, lines: list[str]) -> str:
        rows: list[list[str]] = []
        for line in lines:
            if re.match(r"^\|?\s*[:\-\|\s]+\|?\s*$", line.strip()):
                continue
            stripped = line.strip().strip("|")
            cells = [self._strip_markdown_noise(cell.strip()) for cell in stripped.split("|")]
            rows.append(cells)

        if not rows:
            return ""

        col_count = max(len(r) for r in rows)
        for row in rows:
            if len(row) < col_count:
                row.extend([""] * (col_count - len(row)))

        widths = [max(len(row[col]) for row in rows) for col in range(col_count)]

        def render_row(row: list[str]) -> str:
            cols = [f" {row[i].ljust(widths[i])} " for i in range(col_count)]
            return "|" + "|".join(cols) + "|"

        sep = "+" + "+".join(["-" * (w + 2) for w in widths]) + "+"
        output = [sep, render_row(rows[0]), sep]
        for row in rows[1:]:
            output.append(render_row(row))
        output.append(sep)
        return "\n".join(output)

    def _handle_local_tool(self, action: str, parameters: dict[str, Any]) -> str | None:
        """Execute tools that do not require external scripts."""
        if action == "inspect_host_environment":
            return self._inspect_host_environment()

        if action == "verify_cluster_health":
            workspace = str(parameters.get("workspace", ""))
            report = self.cluster_verifier.verify(workspace)
            return f"POSTCONDITION STATUS: {report.status}\n{report.as_tool_result()}"

        if action == "propose_custom_topology":
            normalized = {
                "nodes": int(parameters["node_count"]),
                "node_cpu": int(parameters["node_cpu"]),
                "node_memory_mb": int(parameters["node_ram_gb"]) * 1024,
                "ceph_disk_gib": int(parameters["ceph_disk_gb"]),
                "ceph_disks_per_node": int(parameters.get("ceph_disks_per_node", 1)),
                "local_disk_gib": int(parameters.get("local_disk_gib", 0)),
                "reasoning": parameters.get("reasoning", ""),
                "trade_offs": parameters.get("trade_offs", ""),
                "alternative": parameters.get("alternative", ""),
            }
            if "root_disk_gb" in parameters:
                normalized["root_disk_gib"] = int(parameters["root_disk_gb"])
            if "dataset_size_gib" in parameters:
                normalized["dataset_size_gib"] = int(parameters["dataset_size_gib"])
            result = self._sizing_recommendation(normalized)
            network_mode = parameters.get("network_mode", STANDARD_NETWORK_MODE)
            result += (
                f"\nNetwork layout: {network_mode} "
                "(plane CIDRs are resolved and collision-checked in the exact deploy plan)"
            )
            if network_mode == SEGREGATED_NETWORK_MODE:
                result += (
                    "\nDedicated planes: mgmt0 / IP-free OVN uplink / "
                    "OVN underlay / Ceph public+internal"
                )
            return result

        if action == "get_sizing_recommendation":
            normalized = dict(parameters)
            if "tier" in normalized:
                normalized["sizing_tier"] = normalized.pop("tier")
            return self._sizing_recommendation(normalized)

        if action == "get_documentation":
            topic = parameters.get("topic", "microcloud")
            url = parameters.get("url")
            if url:
                doc = self.doc_fetcher.fetch_by_url(url)
            else:
                doc = self.doc_fetcher.fetch_by_topic(topic)
            if doc.get("error"):
                return f"Could not fetch documentation: {doc['error']}"
            title = doc.get("title", topic)
            content = doc.get("content", "")
            fetched_at = doc.get("fetched_at", "unknown")
            return (
                f"Doc: {title}\nSource: {doc['url']}\nRetrieved: {fetched_at}\n\n{content[:6000]}"
            )

        return None

    def _sizing_recommendation(self, parameters: dict[str, Any]) -> str:
        state = self._collect_host_state(force=True)
        if not state.get("cpu_cores") or not state.get("ram_total_mb"):
            logger.error("Cannot size a lab without measured host CPU and RAM.")
            return "Error: host CPU/RAM measurements are unavailable; refresh host inspection."
        capacity = self._capacity_snapshot(state)
        sizing = self._size_topology(parameters, capacity)
        plan = ExecutionPlan(
            action="deploy_microcloud",
            parameters=parameters,
            summary="Validate sizing recommendation",
            topology=sizing.topology,
            capacity=capacity,
        )
        validation = self.plan_validator.validate(plan)
        sections = [
            sizing.summary(),
            f"Storage pool: {capacity.storage_pool}\n{self._format_overcommit_evidence(plan)}",
        ]
        if not validation.valid:
            errors = "\n".join(f"- {error}" for error in validation.errors)
            sections.insert(
                0, f"Error: sizing does not fit the current allocation budget:\n{errors}"
            )
            if self._build_lab_overcommit_plan(plan, validation.errors) is not None:
                sections.append(
                    "A bounded RAM fallback is possible, but it requires a separate "
                    "assessment and explicit confirmation when requesting deployment."
                )
        if self._uses_lab_overcommit(plan):
            sections.append(
                "CPU allocation exceeds host logical CPUs. Shared-host contention can "
                "affect latency and benchmark results; deployment requires confirmation."
            )
        for field, heading in (
            ("reasoning", "AI rationale"),
            ("trade_offs", "Trade-offs"),
            ("alternative", "Alternative"),
        ):
            if parameters.get(field):
                sections.append(f"{heading}: {parameters[field]}")
        return "\n\n".join(sections)

    def _inspect_host_environment(self) -> str:
        """Collect host facts for grounded planning decisions."""
        state = self._collect_host_state(force=True)
        return self._format_host_state_report(state)

    def _run_host_cmd(self, cmd: str, timeout: int = 10) -> str:
        """Run a read-only host probe and return trimmed stdout (or '' on failure)."""
        try:
            res = subprocess.run(
                ["bash", "-lc", cmd],
                capture_output=True,
                text=True,
                cwd=self.config.repo_root,
                timeout=timeout,
            )
            return (res.stdout or "").strip()
        except Exception:
            return ""

    def _run_host_cmd_checked(self, cmd: str, timeout: int = 10) -> str:
        """Run a capacity-critical host probe and surface any failure."""
        try:
            result = subprocess.run(
                ["bash", "-lc", cmd],
                capture_output=True,
                text=True,
                cwd=self.config.repo_root,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Host probe failed: {cmd}: {exc}") from exc
        if result.returncode != 0:
            detail = " ".join((result.stderr or result.stdout or "").split())
            raise RuntimeError(f"Host probe failed: {cmd}: {detail or 'unknown error'}")
        return (result.stdout or "").strip()

    def _collect_host_state(self, force: bool = False) -> dict[str, Any]:
        """Collect rich, structured host facts used for AI grounding.

        Cached for a short TTL so we can inject it into the prompt every turn
        without repeatedly shelling out. Set force=True for an explicit refresh
        (e.g. the inspect_host_environment tool).
        """
        now = time.time()
        if (
            not force
            and self._host_state_cache is not None
            and (now - self._host_state_cache_ts) < self._host_state_ttl
        ):
            return self._host_state_cache

        cpu_cores = self._parse_int(self._run_host_cmd("nproc 2>/dev/null"), default=0)
        ram_total_mb = self._parse_int(
            self._run_host_cmd("awk '/MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null"),
            default=0,
        )
        ram_available_mb = self._parse_int(
            self._run_host_cmd(
                "awk '/MemAvailable:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null"
            ),
            default=0,
        )
        disks = self._run_host_cmd(
            "lsblk -dn -o NAME,SIZE,TYPE | awk '$3==\"disk\" {print $1\":\"$2}' | paste -sd ',' -"
        )
        networks_raw = self._run_host_cmd(
            "lxc network list --format csv 2>/dev/null | awk -F',' '{print $1}' | paste -sd ',' -"
        )
        pools_raw = self._run_host_cmd(
            "lxc storage list --format csv 2>/dev/null | awk -F',' '{print $1}' | paste -sd ',' -"
        )
        lxd_version = self._run_host_cmd(
            "lxc version 2>/dev/null | awk '/Server version:/ {print $3; exit}'"
        )

        pools = [p.strip() for p in pools_raw.split(",") if p.strip()] if pools_raw else []
        primary_pool = "default" if "default" in pools else (pools[0] if pools else "default")
        storage_available_gib = self._get_pool_available_gib(primary_pool)
        (
            environments,
            consumed_cpu,
            consumed_ram_mb,
            allocations_complete,
            stopped_allocations,
        ) = self._collect_environment_usage()
        consumed_ram_gb = consumed_ram_mb / 1024

        state: dict[str, Any] = {
            "cpu_cores": cpu_cores,
            "ram_total_mb": ram_total_mb,
            "ram_available_mb": ram_available_mb,
            "disks": disks or "unknown",
            "lxd_networks": networks_raw or "unknown",
            "lxd_storage_pools": pools_raw or "unknown",
            "primary_pool": primary_pool,
            "storage_available_gib": storage_available_gib,
            "lxd_version": lxd_version or "unknown",
            "environments": environments,
            "consumed_cpu": consumed_cpu,
            "consumed_ram_mb": consumed_ram_mb,
            "consumed_ram_gb": consumed_ram_gb,
            "allocations_complete": allocations_complete,
            "cluster_manager_status": (
                self._run_host_cmd(
                    "lxc --project default list local:^lab-cluster-manager$ -c s -f csv 2>/dev/null"
                )
                or "not installed"
            ),
            "pkg_cache_status": (
                self._run_host_cmd(
                    "lxc --project default list local:^lab-pkg-cache$ -c s -f csv 2>/dev/null"
                )
                or "not enabled"
            ),
            **stopped_allocations,
        }

        self._host_state_cache = state
        self._host_state_cache_ts = now
        return state

    def _get_pool_available_gib(self, pool: str) -> int:
        """Measure the selected pool, never substitute another filesystem's free space."""
        path = f"/1.0/storage-pools/{quote(pool, safe='')}/resources"
        raw = self._run_host_cmd_checked(f"lxc query {shlex.quote(path)}")
        error = (
            f"Available space in LXD pool '{pool}' could not be measured safely. "
            "Check its resource metrics before requesting sizing or deployment."
        )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(error) from exc
        metrics = payload.get("metadata", payload) if isinstance(payload, dict) else None
        space = metrics.get("space") if isinstance(metrics, dict) else None
        if not isinstance(space, dict):
            raise RuntimeError(error)
        total = space.get("total")
        used = space.get("used")
        if (
            not isinstance(total, int)
            or isinstance(total, bool)
            or not isinstance(used, int)
            or isinstance(used, bool)
            or total <= 0
            or not 0 <= used <= total
        ):
            raise RuntimeError(error)
        return (total - used) // (1024**3)

    def _collect_environment_usage(
        self,
    ) -> tuple[list[dict[str, Any]], int, int, bool, dict[str, Any]]:
        """Count active commitments and report stopped commitments separately.

        Lab VMs follow the naming pattern '<prefix>-node-<n>'. We group by prefix,
        but CPU/RAM totals include active instances in every project.
        """
        stopped: dict[str, Any] = {
            "stopped_instances": 0,
            "stopped_cpu": 0,
            "stopped_ram_mb": 0,
            "stopped_allocations_complete": True,
        }
        try:
            csv_out = self._run_host_cmd_checked(
                "lxc list --all-projects --format csv "
                "-c e,n,s,config:limits.cpu,config:limits.memory",
                timeout=20,
            )
        except RuntimeError as exc:
            logger.warning("Could not collect LXD allocation limits: %s", exc)
            return [], 0, 0, False, stopped
        if not csv_out:
            return [], 0, 0, True, stopped

        groups: dict[str, dict[str, Any]] = {}
        total_cpu = 0
        total_ram_mb = 0
        complete = True
        for cols in csv.reader(csv_out.splitlines()):
            cols = [column.strip() for column in cols]
            if len(cols) < 5 or not cols[1]:
                logger.warning("Malformed LXD allocation row; inventory is incomplete.")
                complete = False
                continue
            name = cols[1]
            cpu = self._parse_cpu_limit(cols[3])
            ram_mb = self._parse_memory_mb(cols[4])
            is_stopped = cols[2].upper() == "STOPPED"
            if is_stopped:
                stopped["stopped_instances"] += 1
                stopped["stopped_cpu"] += cpu or 0
                stopped["stopped_ram_mb"] += ram_mb or 0
                if cpu is None or ram_mb is None:
                    stopped["stopped_allocations_complete"] = False
            else:
                if cpu is None or ram_mb is None:
                    logger.warning(
                        "Active LXD limits are unbounded or unsupported: %s/%s",
                        cols[0],
                        name,
                    )
                    complete = False
                total_cpu += cpu or 0
                total_ram_mb += ram_mb or 0

            match = re.match(r"^(?P<prefix>.+)-node-\d+$", name)
            if not match:
                continue
            prefix = match.group("prefix")
            node_cpu = cpu or 0
            node_ram_mb = ram_mb or 0

            env = groups.setdefault(
                prefix,
                {
                    "name": prefix,
                    "nodes": 0,
                    "node_cpu": node_cpu,
                    "node_ram_gb": node_ram_mb / 1024,
                    "total_cpu": 0,
                    "total_ram_gb": 0,
                    "active_nodes": 0,
                    "stopped_nodes": 0,
                },
            )
            env["nodes"] += 1
            env["total_cpu"] += node_cpu
            env["total_ram_gb"] += node_ram_mb / 1024
            env["stopped_nodes" if is_stopped else "active_nodes"] += 1

        return list(groups.values()), total_cpu, total_ram_mb, complete, stopped

    @staticmethod
    def _parse_int(value: str, default: int = 0) -> int:
        match = re.search(r"-?\d+", value or "")
        return int(match.group(0)) if match else default

    @staticmethod
    def _parse_memory_gb(value: str) -> int:
        """Parse an LXD memory limit like '8GiB' / '8192MiB' into whole GB."""
        parsed = LabOrchestrator._parse_memory_mb(value)
        return int(parsed / 1024) if parsed is not None else 0

    @staticmethod
    def _parse_memory_mb(value: str) -> int | None:
        """Account in whole MiB, rounding allocations up rather than undercounting."""
        size = LabOrchestrator._parse_byte_size(value)
        if size is None or not size:
            return None
        return int((size / (1024**2)).to_integral_value(rounding=ROUND_CEILING))

    @staticmethod
    def _parse_byte_size(value: str) -> Decimal | None:
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)", (value or "").strip())
        if match is None:
            return None
        units = {
            "": 1,
            "b": 1,
            "kb": 1000,
            "mb": 1000**2,
            "gb": 1000**3,
            "tb": 1000**4,
            "kib": 1024,
            "mib": 1024**2,
            "gib": 1024**3,
            "tib": 1024**4,
        }
        multiplier = units.get(match.group(2).lower())
        if multiplier is None:
            return None
        return Decimal(match.group(1)) * multiplier

    @staticmethod
    def _parse_cpu_limit(value: str) -> int | None:
        """Return numeric vCPU limits, including CPU-set syntax such as 0-3,6."""
        if not value:
            return None
        if value.isdigit():
            return int(value) or None
        cpus: set[int] = set()
        try:
            for item in value.split(","):
                if "-" in item:
                    start, end = (int(part) for part in item.split("-", 1))
                    if start > end:
                        return None
                    cpus.update(range(start, end + 1))
                else:
                    cpus.add(int(item))
        except ValueError:
            return None
        return len(cpus) if cpus else None

    @staticmethod
    def _tier_to_profile(tier_str: str | None, workload: str = "") -> str:
        return SizingAdvisor.profile_for(tier_str, workload)

    def _format_host_state_report(self, state: dict[str, Any]) -> str:
        """Human-readable host snapshot returned by inspect_host_environment."""
        envs = state.get("environments", [])
        if envs:
            env_lines = "\n".join(
                f"    - {e['name']}: {e['nodes']} nodes "
                f"({e.get('stopped_nodes', 0)} stopped) "
                f"({e['node_cpu']} vCPU / {e['node_ram_gb']} GB each, "
                f"total {e['total_cpu']} vCPU / {e['total_ram_gb']} GB)"
                for e in envs
            )
        else:
            env_lines = "    (none)"

        ram_total_gb = round(state.get("ram_total_mb", 0) / 1024, 1)
        ram_avail_gb = round(state.get("ram_available_mb", 0) / 1024, 1)
        return (
            "Host environment snapshot\n"
            "  Deployment mode : nested-lxd-lab (OpenTofu creates MicroCloud VMs)\n"
            "  Ceph disk model : per-node virtual block volumes are provisioned automatically\n"
            f"  Logical CPUs     : {state.get('cpu_cores', 'unknown')}\n"
            f"  RAM              : {ram_total_gb} GB total ({ram_avail_gb} GB available)\n"
            f"  Disk devices     : {state.get('disks', 'unknown')}\n"
            f"  LXD version      : {state.get('lxd_version', 'unknown')}\n"
            f"  LXD networks     : {state.get('lxd_networks', 'unknown')}\n"
            f"  LXD storage pool : {state.get('lxd_storage_pools', 'unknown')} "
            f"(~{state.get('storage_available_gib', 0)} GiB free in '{state.get('primary_pool', 'default')}')\n"
            f"  Active allocations: {state.get('consumed_cpu', 0)} vCPU / "
            f"{state.get('consumed_ram_mb', 0) / 1024:g} GiB RAM\n"
            f"  Stopped instances: {state.get('stopped_instances', 0)} (excluded from active budget)\n"
            f"  Stopped known limits: {state.get('stopped_cpu', 0)} vCPU / "
            f"{state.get('stopped_ram_mb', 0) / 1024:g} GiB RAM "
            f"(all stopped limits readable: {state.get('stopped_allocations_complete', True)})\n"
            "  Lab environments (including stopped members):\n"
            f"{env_lines}"
        )

    def _format_host_state_for_prompt(self, state: dict[str, Any]) -> str:
        """Compact, capacity-focused context injected into the AI system prompt."""
        cpu = state.get("cpu_cores", 0)
        ram_total_gb = round(state.get("ram_total_mb", 0) / 1024)
        ram_avail_gb = round(state.get("ram_available_mb", 0) / 1024)
        pool = state.get("primary_pool", "default")
        free_storage = state.get("storage_available_gib", 0)
        consumed_cpu = state.get("consumed_cpu", 0)
        consumed_ram_mb = state.get("consumed_ram_mb", 0)
        strict = self._capacity_snapshot(state)
        versions = load_versions(self.config.versions_file)

        envs = state.get("environments", [])
        if envs:
            env_lines = "\n".join(
                f"    - {e['name']}: {e['nodes']} nodes "
                f"({e.get('active_nodes', e['nodes'])} running, {e.get('stopped_nodes', 0)} stopped; "
                f"~{e['total_cpu']} vCPU / {e['total_ram_gb']} GB)"
                for e in envs
            )
        else:
            env_lines = "    (none)"

        return (
            f"  Product tracks: MicroCloud {versions['MICROCLOUD_CHANNEL']}, "
            f"LXD {versions['LXD_CHANNEL']}, MicroCeph {versions['MICROCEPH_CHANNEL']}, "
            f"MicroOVN {versions['MICROOVN_CHANNEL']} (image {versions['UBUNTU_IMAGE']})\n"
            f"  Host capacity : {cpu} logical CPUs | {ram_total_gb} GB RAM total "
            f"({ram_avail_gb} GB available) | {free_storage} GiB free in pool '{pool}'\n"
            f"  LXD version   : {state.get('lxd_version', 'unknown')}\n"
            f"  LXD networks  : {state.get('lxd_networks', 'unknown')}\n"
            f"  Active LXD allocations: {consumed_cpu} vCPU / "
            f"{int(consumed_ram_mb) / 1024:g} GiB RAM\n"
            f"  Stopped instances excluded: {state.get('stopped_instances', 0)}; "
            f"known future limits {state.get('stopped_cpu', 0)} vCPU / "
            f"{state.get('stopped_ram_mb', 0) / 1024:g} GiB RAM "
            f"(complete: {state.get('stopped_allocations_complete', True)}). "
            "Recheck capacity before restarting them.\n"
            f"  Active allocation inventory complete: {strict.allocations_complete}\n"
            f"  Shared demo services: Cluster Manager={state.get('cluster_manager_status', 'not installed')}, "
            f"APT cache={state.get('pkg_cache_status', 'not enabled')}\n"
            "  Lab environments (including stopped members):\n"
            f"{env_lines}\n"
            f"  New lab budget: {strict.cpu_available} vCPU "
            f"(CPU allocation limit {CPU_OVERCOMMIT_RATIO:g}:1) / "
            f"{strict.ram_available_mb / 1024:g} GiB RAM (normal host reserve) / "
            f"{strict.storage_available_gib} GiB storage (no overcommit).\n"
            "  CPU allocation is not CPU usage or guaranteed performance. "
            "Use sizing tools for exact totals; do not recalculate them."
        )

    # Whitelist of parameters each script actually accepts.
    # Any parameter NOT in this map will be silently dropped to prevent
    # the AI from hallucinating options and crashing the scripts.
    _SCRIPT_ACCEPTED_PARAMS: dict[str, set[str]] = {
        "prep_host": set(),
        "install_inference_snap": {"engine", "model"},
        "deploy_microcloud": {
            "scenario",
            "nodes",
            "sizing_tier",
            "node_cpu",
            "node_memory_mb",
            "root_disk_gib",
            "ceph_disk_gib",
            "ceph_disks_per_node",
            "local_disk_gib",
            "storage_pool",
            "network_mode",
            "uplink_cidr",
            "ovn_underlay_cidr",
            "ceph_network_cidr",
            "resource_namespace",
            "user_prefix",
            "ssh_key",
        },
        "delete_environment": {
            "workspace",
            "include_cluster_manager",
            "expected_state_lineage",
            "expected_state_serial",
            "expected_current_nodes",
            "expected_target_nodes",
        },
        "list_environments": set(),
        "reconcile_environment": {
            "workspace",
            "expected_state_lineage",
            "expected_state_serial",
            "expected_current_nodes",
            "expected_target_nodes",
        },
        "rebuild_environment": {
            "workspace",
            "scenario",
            "nodes",
            "sizing_tier",
            "node_cpu",
            "node_memory_mb",
            "root_disk_gib",
            "ceph_disk_gib",
            "ceph_disks_per_node",
            "local_disk_gib",
            "storage_pool",
            "network_mode",
            "uplink_cidr",
            "ovn_underlay_cidr",
            "ceph_network_cidr",
            "resource_namespace",
            "user_prefix",
            "ssh_key",
            "expected_state_lineage",
            "expected_state_serial",
            "expected_current_nodes",
            "expected_target_nodes",
        },
        "scale_environment": {
            "workspace",
            "target_nodes",
            "expected_state_lineage",
            "expected_state_serial",
            "expected_current_nodes",
            "expected_target_nodes",
        },
        "add_cluster_node": {
            "workspace",
            "add_nodes",
            "expected_state_lineage",
            "expected_state_serial",
            "expected_current_nodes",
            "expected_target_nodes",
        },
        "verify_cluster_health": {"workspace"},
        "run_preflight_check": {"skip_network"},
        "manage_environment_power": {"workspace", "action"},
        "manage_dr_demo": {
            "action",
            "with_cluster_manager",
            "node_cpu",
            "node_memory_mb",
            "root_disk_gib",
            "ceph_disk_gib",
            "storage_pool",
        },
        "manage_cluster_manager": {"action", "workspace"},
        "manage_package_cache": {"action"},
    }

    def _execute_action(self, action: str, parameters: dict[str, Any]) -> str:
        """Execute script-backed actions."""
        try:
            script_map = {
                "prep_host": self.config.prep_host_script,
                "install_inference_snap": self.config.install_inference_script,
                "deploy_microcloud": self.config.deploy_microcloud_script,
                "delete_environment": self.config.cleanup_microcloud_script,
                "reconcile_environment": self.config.reconcile_microcloud_script,
                "rebuild_environment": self.config.rebuild_microcloud_script,
                "list_environments": self.config.list_environments_script,
                "scale_environment": self.config.scale_microcloud_script,
                "add_cluster_node": self.config.add_cluster_node_script,
                "verify_cluster_health": self.config.verify_cluster_health_script,
                "run_preflight_check": self.config.preflight_script,
                "manage_environment_power": self.config.power_management_script,
                "manage_dr_demo": self.config.dr_demo_script,
                "manage_cluster_manager": self.config.cluster_manager_script,
                "manage_package_cache": self.config.pkg_cache_script,
            }

            script_path = script_map.get(action)
            if not script_path:
                return f"No script mapped for action: {action}"

            accepted = self._SCRIPT_ACCEPTED_PARAMS.get(action, set())
            cmd = ["bash", str(script_path)]
            for key, value in parameters.items():
                if value is None or key not in accepted:
                    continue
                if isinstance(value, bool):
                    value = "true" if value else "false"
                # Guard: model sometimes passes full workspace name as user_prefix.
                # deploy_microcloud.sh appends _microcloud itself, so strip it.
                if key == "user_prefix" and isinstance(value, str):
                    value = value.removesuffix("_microcloud")
                cmd.append(f"--{key.replace('_', '-')}={value}")

            if action_is_mutating(action, parameters) and action not in {
                "prep_host",
                "install_inference_snap",
            }:
                cmd.append("--auto-approve")

            logger.info(f"Running: {' '.join(cmd)}")
            capture_only = action in (
                "deploy_microcloud",
                "reconcile_environment",
                "rebuild_environment",
                "delete_environment",
                "scale_environment",
                "add_cluster_node",
                "verify_cluster_health",
                "run_preflight_check",
                "manage_environment_power",
                "manage_dr_demo",
                "manage_cluster_manager",
                "manage_package_cache",
            )
            output_lines: list[str] = []
            status_label = {
                "deploy_microcloud": "Deployment",
                "reconcile_environment": "Reconciliation",
                "rebuild_environment": "Rebuild",
                "delete_environment": "Cleanup",
                "scale_environment": "Scaling",
                "add_cluster_node": "Node Addition",
                "verify_cluster_health": "Health Check",
                "run_preflight_check": "Preflight Check",
                "manage_environment_power": "Power Control",
                "manage_dr_demo": "2-Site DR Demo",
                "manage_cluster_manager": "Cluster Manager",
                "manage_package_cache": "Download Cache",
            }.get(action, "Operation")

            if capture_only:
                self.ui.print_operation_progress(status_label, "Started — streaming checkpoints...")

            operation_started = time.monotonic()
            operation_timed_out = False
            child_env = self._script_environment()
            inherited_fds: tuple[int, ...] = ()
            if self._infrastructure_lock_fd is not None:
                child_env["LAB_AI_TERRAFORM_LOCK_FD"] = str(self._infrastructure_lock_fd)
                inherited_fds = (self._infrastructure_lock_fd,)
            with subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.config.repo_root,
                start_new_session=True,
                env=child_env,
                pass_fds=inherited_fds,
            ) as proc:
                assert proc.stdout is not None
                output_fd = proc.stdout.fileno()
                os.set_blocking(output_fd, False)
                milestone_pattern = re.compile(
                    r"\[INFO\]|\[WARN\]|\[ERROR\]|\[SUCCESS\]|"
                    r"Apply complete|Destroy complete|PLAY RECAP|TASK \[",
                    flags=re.IGNORECASE,
                )

                while True:
                    ready, _, _ = select.select([output_fd], [], [], 0.5)
                    if ready:
                        try:
                            chunk = os.read(output_fd, 65536)
                        except BlockingIOError:
                            chunk = b""
                        if chunk:
                            text_chunk = chunk.decode("utf-8", errors="replace")
                            output_lines.append(text_chunk)
                            if capture_only:
                                for line in text_chunk.splitlines():
                                    if milestone_pattern.search(line):
                                        self.ui.print_operation_progress(
                                            status_label,
                                            line.strip(),
                                        )
                            else:
                                print(text_chunk, end="", flush=True)

                    if time.monotonic() - operation_started > self.config.operation_timeout:
                        operation_timed_out = True
                        self._terminate_process_group(proc)
                        break

                    if proc.poll() is not None:
                        break

                while True:
                    try:
                        tail = os.read(output_fd, 65536)
                    except BlockingIOError:
                        break
                    if not tail:
                        break
                    output_lines.append(tail.decode("utf-8", errors="replace"))

                proc.wait()
            if capture_only:
                self.ui.print_phase("done", f"{status_label} finished")

            output = "".join(output_lines)
            if operation_timed_out:
                return (
                    f"Error: {status_label} timed out after "
                    f"{self.config.operation_timeout} seconds.\n{output[-2000:]}"
                )
            if proc.returncode != 0:
                return f"Script failed (exit {proc.returncode}):\n{output[-2000:]}"
            return output or "(no output)"

        except Exception as exc:
            logger.error(f"Action execution error: {exc}")
            return f"Error: {exc}"

    @staticmethod
    def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
        """Terminate an operation and every child process it started."""
        group_id = proc.pid
        try:
            os.killpg(group_id, signal.SIGTERM)
        except ProcessLookupError:
            return

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.killpg(group_id, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            try:
                os.killpg(group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass

        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def _run_script(self, script_path) -> str:
        result = subprocess.run(
            ["bash", str(script_path)],
            capture_output=True,
            text=True,
            timeout=self.config.response_timeout,
            cwd=self.config.repo_root,
            env=self._script_environment(),
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout)
        return result.stdout.strip()

    def _script_environment(self) -> dict[str, str]:
        """Return the environment contract shared by all lifecycle scripts."""
        child_env = os.environ.copy()
        if get_snap_root() is None:
            child_env.pop("SNAP", None)
            child_env.pop("SNAP_USER_COMMON", None)
        child_env["LAB_AI_TERRAFORM_DIR"] = str(self.config.terraform_dir)
        child_env["LAB_AI_VERSIONS_FILE"] = str(self.config.versions_file)
        return child_env

    def _record_deployment(self, action, parameters, result):
        record = {
            "timestamp": datetime.now().isoformat(),
            "action": action,
            "parameters": parameters,
            "success": not self._is_failed_tool_result(result),
            "result_preview": result[:200],
        }
        self.deployment_history.append(record)
        self._save_history()

    def _prepare_tool_result_for_ai(self, action: str, tool_result: str) -> str:
        """Trim very large tool outputs before feeding them back to the model."""
        max_chars = 6000
        deploy_tail_chars = 2000

        if not tool_result:
            return "(no output)"

        if action in ("deploy_microcloud", "rebuild_environment", "reconcile_environment", "scale_environment"):
            access_details = self._extract_deployment_access_details(tool_result)
            if len(tool_result) > deploy_tail_chars:
                compact = (
                    "Operation finished. Full logs were streamed to the terminal and omitted for context safety.\n"
                    f"Tail ({deploy_tail_chars} chars):\n{tool_result[-deploy_tail_chars:]}"
                )
                if access_details:
                    return f"{access_details}\n\n{compact}"
                return compact
            if access_details:
                return f"{access_details}\n\n{tool_result}"

        if len(tool_result) > max_chars:
            head_chars = max_chars // 2
            tail_chars = max_chars - head_chars
            return (
                f"Tool output truncated for context safety (original length: {len(tool_result)} chars).\n"
                f"Head ({head_chars} chars):\n{tool_result[:head_chars]}\n\n"
                f"Tail ({tail_chars} chars):\n{tool_result[-tail_chars:]}"
            )

        return tool_result

    def _extract_deployment_access_details(self, tool_result: str) -> str:
        """Extract deterministic access details (IPs/UI/commands) from deploy script output."""
        if not tool_result:
            return ""

        env_match = re.search(r"^\s*Environment\s+(\S+)\s*$", tool_result, flags=re.MULTILINE)
        workspace = env_match.group(1) if env_match else ""

        node_rows = re.findall(
            r"^\s*(\S+-node-\d+)\s+(\d+\.\d+\.\d+\.\d+|N/A)\s+(https?://\S+|-)\s*$",
            tool_result,
            flags=re.MULTILINE,
        )

        if not workspace and not node_rows:
            return ""

        lines = ["Deployment access details:"]
        if workspace:
            lines.append(f"- Workspace: {workspace}")

        if node_rows:
            lines.append("- Nodes:")
            for node_name, ip, ui_url in node_rows:
                node_bits = [f"{node_name}"]
                node_bits.append(f"IP={ip}")
                if ui_url != "-":
                    node_bits.append(f"UI={ui_url}")
                lines.append(f"  - {', '.join(node_bits)}")

            first_node, first_ip, _ = node_rows[0]
            lines.append("- Quick access:")
            lines.append(f"  - LXD shell: lxc exec {first_node} -- bash")
            if first_ip != "N/A":
                lines.append(f"  - SSH: ssh ubuntu@{first_ip}")

        return "\n".join(lines)

    def _load_history(self):
        if self.config.history_file.exists():
            try:
                with open(self.config.history_file, encoding="utf-8") as f:
                    self.deployment_history = json.load(f)
            except Exception as exc:
                logger.error(f"Error loading history: {exc}")

    def _save_history(self):
        try:
            self.config.history_file.write_text(
                json.dumps(self.deployment_history, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            logger.error(f"Error saving history: {exc}")

    def _print_help(self):
        self.ui.print_help()
