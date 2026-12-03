from io import StringIO

from rich.console import Console

from lab_ai_assistant.ui import ChatUI


def test_confirmation_panel_has_one_consistent_yes_instruction() -> None:
    output = StringIO()
    ui = ChatUI(Console(file=output, force_terminal=False, width=100))

    ui.print_confirmation_prompt(
        "OVERCOMMIT WARNING",
        "Approve this exact overcommit risk-bound plan?",
    )

    rendered = output.getvalue()
    assert "Approve this exact overcommit risk-bound plan?" in rendered
    assert "(reply 'yes' to confirm)" in rendered
    assert "approve overcommit" not in rendered.lower()


def test_help_distinguishes_live_sizing_from_reference_targets() -> None:
    output = StringIO()
    ui = ChatUI(Console(file=output, force_terminal=False, width=120))

    ui.print_help()

    rendered = output.getvalue()
    assert "live host budgets" in rendered
    assert "sizing tiers" in rendered
    assert "reference targets" in rendered


def test_welcome_banner_displays_model_host_summary_and_beginner_prompts() -> None:
    output = StringIO()
    ui = ChatUI(Console(file=output, force_terminal=False, width=120))

    ui.print_welcome(
        model_info="qwen3-5 · qwen-3-5-9b-q4-k-m",
        host_summary="Host: 16 CPUs · 32 GB RAM · 280 GiB free in 'default'",
    )

    rendered = output.getvalue()
    assert "qwen3-5 · qwen-3-5-9b-q4-k-m" in rendered
    assert "Host: 16 CPUs · 32 GB RAM" in rendered
    assert "I want to try MicroCloud for the first time." in rendered

