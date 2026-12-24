"""User preferences and application paths."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from starbash.analytics import analytics_enabled, analytics_include_user
from starbash.paths import get_user_config_path, get_user_data_dir, get_user_documents_dir
from starbash.preferences import auto_reindex_enabled, confirm_above_sessions
from starbash.ui.qt.pages.base import Page

__all__ = ["SettingsPage"]


class SettingsPage(Page):
    """Edit the same user settings as ``sb user ...``."""

    nav_title = "Settings"
    subtitle = (
        "Your name, email, indexing and analytics preferences, and where Starbash keeps data."
    )

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.addLayout(self.heading())

        self._name = QLineEdit()
        self._name.setPlaceholderText("Used for attribution in generated images")
        self._email = QLineEdit()
        self._email.setPlaceholderText("Optional, for attribution and support")
        self._website = QLineEdit()
        self._website.setPlaceholderText(
            "Optional, defaults to your GitHub Pages site if published"
        )
        self._license = QLineEdit()
        self._license.setPlaceholderText("Optional, e.g. CC-BY-4.0")
        self._auto_reindex = QCheckBox("Scan my image folders before each processing run")
        self._confirm_above = QSpinBox()
        self._confirm_above.setRange(0, 1_000_000)
        self._confirm_above.setSpecialValueText("Never ask")
        self._confirm_above.setToolTip(
            "Ask before starting a run with more sessions than this.  A small run "
            "is quick, so it just starts; 0 never asks."
        )
        self._analytics = QCheckBox("Send anonymous crash reports and usage data")
        self._include_email = QCheckBox("Include my email with crash reports")

        form = QFormLayout()
        form.addRow("Name", self._name)
        form.addRow("Email", self._email)
        form.addRow("Website", self._website)
        form.addRow("License", self._license)
        form.addRow("Indexing", self._auto_reindex)
        form.addRow("Confirm runs over (sessions)", self._confirm_above)
        form.addRow("Analytics", self._analytics)
        form.addRow("", self._include_email)
        layout.addLayout(form)

        self._save = QPushButton("Save settings")
        self._save.setObjectName("Primary")
        self._save.clicked.connect(self._on_save)

        bar = QHBoxLayout()
        bar.addWidget(self._save)
        bar.addStretch(1)
        layout.addLayout(bar)

        locations = QLabel(
            f"Config: {get_user_config_path()}\n"
            f"Data: {get_user_data_dir()}\n"
            f"Documents: {get_user_documents_dir()}"
        )
        locations.setObjectName("PageSubtitle")
        locations.setWordWrap(True)
        layout.addWidget(locations)
        layout.addStretch(1)

    def refresh(self) -> None:
        """Load the current user preferences."""
        repo = self.sb.user_repo
        self._name.setText(str(repo.get("user.name", "") or ""))
        self._email.setText(str(repo.get("user.email", "") or ""))
        self._website.setText(str(repo.get("user.website", "") or ""))
        self._license.setText(str(repo.get("user.license", "") or ""))
        self._auto_reindex.setChecked(auto_reindex_enabled(repo))
        self._confirm_above.setValue(confirm_above_sessions(repo))
        self._analytics.setChecked(analytics_enabled(repo))
        self._include_email.setChecked(analytics_include_user(repo))

    def _on_save(self) -> None:
        repo = self.sb.user_repo
        repo.set("user.name", self._name.text().strip())
        repo.set("user.email", self._email.text().strip())
        repo.set("user.website", self._website.text().strip())
        repo.set("user.license", self._license.text().strip())
        repo.set("reindex.auto", self._auto_reindex.isChecked())
        repo.set("process.confirm_above_sessions", self._confirm_above.value())
        repo.set("analytics.enabled", self._analytics.isChecked())
        repo.set("analytics.include_user", self._include_email.isChecked())
        try:
            repo.write_config()
        except Exception as exc:  # noqa: BLE001 - report, don't crash
            self.show_error(f"Could not save settings: {exc}")
            return
        self.status.emit("Settings saved.")
