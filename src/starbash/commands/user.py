from textwrap import dedent
from typing import Annotated

import typer
from rich.panel import Panel

from starbash.analytics import DEFAULT_ANALYTICS_INCLUDE_USER
from starbash.app import Starbash
from starbash.paths import get_user_documents_dir

app = typer.Typer()


@app.command()
def analytics(
    enable: Annotated[
        bool,
        typer.Argument(
            help="Enable or disable analytics (crash reports and usage data).",
        ),
    ],
) -> None:
    """
    Enable or disable analytics (crash reports and usage data).
    """
    with Starbash("analytics.change") as sb:
        from starbash import console

        sb.analytics.set_attribute("analytics.enabled", enable)
        sb.user_repo.set("analytics.enabled", enable)
        sb.user_repo.write_config()
        status = "enabled" if enable else "disabled"
        console.print(f"Analytics (crash reports) {status}.")


@app.command()
def name(
    user_name: Annotated[
        str,
        typer.Argument(
            help="Your name for attribution in generated images.",
        ),
    ],
) -> None:
    """
    Set your name for attribution in generated images.
    """
    with Starbash("user.name") as sb:
        from starbash import console

        sb.user_repo.set("user.name", user_name)
        sb.user_repo.write_config()
        console.print(f"User name set to: {user_name}")


@app.command()
def email(
    user_email: Annotated[
        str,
        typer.Argument(
            help="Your email for attribution in generated images.",
        ),
    ],
) -> None:
    """
    Set your email for attribution in generated images.
    """
    with Starbash("user.email") as sb:
        from starbash import console

        sb.user_repo.set("user.email", user_email)
        sb.user_repo.write_config()
        console.print(f"User email set to: {user_email}")


@app.command()
def website(
    user_website: Annotated[
        str,
        typer.Argument(
            help="Your website URL for attribution in generated images.",
        ),
    ],
) -> None:
    """
    Set your website URL for attribution in generated images.
    """
    with Starbash("user.website") as sb:
        from starbash import console

        sb.user_repo.set("user.website", user_website)
        sb.user_repo.write_config()
        console.print(f"User website set to: {user_website}")


@app.command()
def license(
    user_license: Annotated[
        str,
        typer.Argument(
            help="Your default license (e.g. CC-BY-4.0) for attribution in generated images.",
        ),
    ],
) -> None:
    """
    Set your default license for attribution in generated images.
    """
    with Starbash("user.license") as sb:
        from starbash import console

        sb.user_repo.set("user.license", user_license)
        sb.user_repo.write_config()
        console.print(f"User license set to: {user_license}")


def _ask_masters(sb: Starbash) -> None:
    from starbash import console
    from starbash.interaction import get_interaction

    interaction = get_interaction()
    has_masters = sb.repo_manager.get_repo_by_kind("master") is not None
    has_processed = sb.repo_manager.get_repo_by_kind("processed") is not None
    if not has_masters or not has_processed:
        want_default_dirs = interaction.confirm(
            dedent("""
            Would you like to create default output directories in your Documents folder
            (recommended - you can change this later with [cyan]'sb repo ...'[/cyan])?
            """),
            default=True,
        )
        if want_default_dirs:
            console.print("Creating default repositories...")

            if not has_masters:
                master_path = str(get_user_documents_dir() / "repos" / "master")
                sb.add_local_repo(path=master_path, repo_type="master")
                console.print(f"✅ Created master repository at: {master_path}")
            if not has_processed:
                processed_path = str(get_user_documents_dir() / "repos" / "processed")
                sb.add_local_repo(path=processed_path, repo_type="processed")
                console.print(f"✅ Created processed repository at: {processed_path}")
            console.print()


def _ask_user_config(sb: Starbash) -> None:
    from starbash import console
    from starbash.interaction import get_interaction

    interaction = get_interaction()

    # Ask for username
    user_name = interaction.text(
        "Enter your name (for attribution in generated images)",
        default=sb.user_repo.get("user.name", ""),
        show_default=False,
    )
    sb.analytics.set_attribute("analytics.use_name", user_name != "")
    if user_name:
        sb.user_repo.set("user.name", user_name)
        console.print(f"✅ Name set to: {user_name}")
    else:
        console.print("[dim]Skipped name[/dim]")

    # Ask for email
    user_email = interaction.text(
        "Enter your email address (for attribution in generated images)",
        default=sb.user_repo.get("user.email", ""),
        show_default=False,
    )
    sb.analytics.set_attribute("analytics.use_email", user_email != "")
    if user_email:
        sb.user_repo.set("user.email", user_email)
        console.print(f"✅ Email set to: {user_email}")
    else:
        console.print("[dim]Skipped email[/dim]")

    # Ask for website (optional)
    user_website = interaction.text(
        "Enter your website URL (optional, for attribution in generated images)",
        default=sb.user_repo.get("user.website", ""),
        show_default=False,
    )
    if user_website:
        sb.user_repo.set("user.website", user_website)
        console.print(f"✅ Website set to: {user_website}")
    else:
        console.print("[dim]Skipped website[/dim]")

    # Ask for license (optional)
    user_license = interaction.text(
        "Enter your preferred license (e.g. CC-BY-4.0, optional, for attribution)",
        default=sb.user_repo.get("user.license", ""),
        show_default=False,
    )
    if user_license:
        sb.user_repo.set("user.license", user_license)
        console.print(f"✅ License set to: {user_license}")
    else:
        console.print("[dim]Skipped license[/dim]")

    # Ask about including email in crash reports
    include_in_reports = interaction.confirm(
        "Would you like to include your email address with crash reports/analytics?\n"
        "(This helps us follow up if we need more information about issues.)",
        default=sb.user_repo.get("analytics.include_user", DEFAULT_ANALYTICS_INCLUDE_USER),
    )
    sb.analytics.set_attribute("analytics.use_email_report", include_in_reports)
    sb.user_repo.set("analytics.include_user", include_in_reports)
    if include_in_reports:
        console.print("✅ Email will be included with crash reports")
    else:
        console.print("❌ Email will NOT be included with crash reports")
    console.print()

    # Save all changes
    sb.user_repo.write_config()


def do_reinit(sb: Starbash) -> None:
    """Do guided 1st time setup for starbash."""
    from starbash import console

    console.print()
    console.print(
        Panel.fit(
            "[bold cyan]Starbash getting started...[/bold cyan]\n\n"
            "Let's do your first time setup.  You can skip any question by pressing Enter.\n"
            "If you need to re-run this setup later, just run: [cyan]'sb user setup'[/cyan]",
            border_style="cyan",
        )
    )
    console.print()
    console.print()
    _ask_user_config(sb)
    _ask_masters(sb)

    console.print(
        Panel.fit(
            dedent("""
            [bold green]Basic setup is complete[/bold green]
            You are almost ready to start using Starbash!

            Recommended next steps (to get your first auto-generated images):
            1. Add your source raw image repositories (starbash will only READ from these):
               [cyan]sb repo add /path/to/your/raw_images[/cyan]
            2. Process your images using automated workflows:
                [cyan]sb process auto[/cyan]
            3. (Highly recommended) Tell your shell to auto-complete starbash commands:
                [cyan]sb shell-complete --install-completion[/cyan]

            This project is currently very 'alpha' but we are eager to have it work for you.
            For full instructions and support [link=https://github.com/geeksville/starbash]visit our github[/link].
            If you find problems or have questions, just open an issue and we'll work with you.
            """),
            border_style="green",
            title="Almost done!",
        )
    )


@app.command()
def setup() -> None:
    """
    Configure starbash via a brief guided process.

    This will ask you for your name, email, and analytics preferences.
    You can skip any question by pressing Enter.
    """
    with Starbash("user.setup") as sb:
        do_reinit(sb)


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context) -> None:
    """Main callback for the Starbash application."""
    if ctx.invoked_subcommand is None:
        from starbash import console

        # No command provided, show help
        console.print(ctx.get_help())
        raise typer.Exit()
