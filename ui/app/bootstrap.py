from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QMessageBox

from ui.app.config import (
    APP_NAME,
    ORGANIZATION_NAME,
    apply_theme,
    get_app_paths,
)
from client.process_manager import BackendServerProcessManager
from client.remote_services import (
    RemoteAgentService,
    RemoteBackendSettingsService,
    RemoteChatSessionService,
    RemoteConversationService,
    RemoteWorkspaceService,
)
from ui.services.api_metrics_service import RemoteAPIMetricsService
from ui.services.settings_service import SettingsService
from ui.services.window_state_service import WindowStateService
from ui.dialogs.login_dialog import LoginDialog
from ui.main_window import MainWindow
from workspace_backend_config import (
    WorkspaceBackendConfig,
    default_backend_config_path,
    ensure_workspace_backend_config,
    load_workspace_backend_config,
    save_workspace_backend_config,
)
from lib.workspace_transport.qt import JSONServerConnection


@dataclass(slots=True)
class AppServices:
    database: object
    backend_connection: JSONServerConnection
    backend_process_manager: BackendServerProcessManager
    settings_service: SettingsService
    window_state_service: WindowStateService
    agent_service: object
    workspace_service: object
    conversation_service: object
    chat_session_service: object
    api_metrics_service: RemoteAPIMetricsService


def create_main_window(app: QApplication) -> MainWindow:
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(ORGANIZATION_NAME)

    settings_service = SettingsService()
    apply_theme(app, settings_service.get_theme())

    paths = get_app_paths()
    config_path = default_backend_config_path(base_dir=paths.base_dir)
    ensure_workspace_backend_config(config_path, default_sqlite_path=paths.database_path)
    backend_config = load_workspace_backend_config(config_path, default_sqlite_path=paths.database_path)
    workdir = Path(__file__).resolve().parents[2]
    process_manager = BackendServerProcessManager(
        host=backend_config.server.host,
        port=backend_config.server.port,
        workdir=workdir,
        config_path=config_path,
        managed_state_path=paths.base_dir / "backend-managed.json",
    )
    try:
        process_manager.ensure_running()
        connection = JSONServerConnection(host=backend_config.server.host, port=backend_config.server.port, parent=app)
        connection.connect_to_server()
        _ensure_authenticated_connection(connection, backend_config=backend_config, config_path=config_path)
        remote_backend_settings = RemoteBackendSettingsService(connection)
    except Exception as exc:  # pragma: no cover - GUI error path
        raise RuntimeError(f"Failed to initialize backend using {config_path}: {exc}") from exc
    settings_service.configure_backend(remote_backend_settings)
    window_state_service = WindowStateService()
    agent_service = RemoteAgentService(connection)
    workspace_service = RemoteWorkspaceService(connection)
    conversation_service = RemoteConversationService(connection, settings_service)
    chat_session_service = RemoteChatSessionService(connection)
    api_metrics_service = RemoteAPIMetricsService(connection, parent=app)
    app.aboutToQuit.connect(api_metrics_service.stop)
    app.aboutToQuit.connect(connection.close)
    app.aboutToQuit.connect(process_manager.shutdown)

    services = AppServices(
        database=str(backend_config.database.sqlite_path or paths.database_path),
        backend_connection=connection,
        backend_process_manager=process_manager,
        settings_service=settings_service,
        window_state_service=window_state_service,
        agent_service=agent_service,
        workspace_service=workspace_service,
        conversation_service=conversation_service,
        chat_session_service=chat_session_service,
        api_metrics_service=api_metrics_service,
    )

    window = MainWindow(services=services)
    window.show()
    return window


def show_bootstrap_error(message: str) -> None:
    dialog = QMessageBox()
    dialog.setIcon(QMessageBox.Icon.Critical)
    dialog.setWindowTitle(APP_NAME)
    dialog.setText(message)
    dialog.exec()


def _ensure_authenticated_connection(
    connection: JSONServerConnection,
    *,
    backend_config: WorkspaceBackendConfig,
    config_path: Path,
) -> None:
    status = connection.request("auth.status")
    if bool(status.get("authenticated")) or bool(status.get("guest")):
        return
    remembered_login = backend_config.auth.saved_login_name.strip() or str(status.get("login_name") or "")
    remembered_password = backend_config.auth.saved_password
    password_optional = bool(status.get("sqlite_allow_all_logins", False))
    if remembered_login and (remembered_password or password_optional):
        try:
            result = connection.request(
                "auth.login",
                {
                    "login_name": remembered_login,
                    "password": remembered_password,
                },
            )
        except Exception:
            result = {}
        if bool(result.get("authenticated")) or bool(result.get("guest")):
            return
    while True:
        dialog = LoginDialog(
            login_name=remembered_login,
            password=remembered_password,
            save_credentials=bool(remembered_login or remembered_password),
            password_optional=password_optional,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            raise RuntimeError("Login is required to continue.")
        remembered_login = dialog.login_name()
        remembered_password = dialog.password()
        try:
            result = connection.request(
                "auth.login",
                {
                    "login_name": remembered_login,
                    "password": remembered_password,
                },
            )
        except Exception as exc:  # pragma: no cover - GUI error path
            QMessageBox.warning(None, "Login Failed", str(exc))
            continue
        if bool(result.get("authenticated")) or bool(result.get("guest")):
            _persist_saved_login_credentials(
                backend_config,
                config_path=config_path,
                login_name=remembered_login,
                password=remembered_password,
                enabled=dialog.save_credentials(),
            )
            return
        QMessageBox.warning(None, "Login Failed", "The backend did not accept those credentials.")


def _persist_saved_login_credentials(
    backend_config: WorkspaceBackendConfig,
    *,
    config_path: Path,
    login_name: str,
    password: str,
    enabled: bool,
) -> None:
    backend_config.auth.saved_login_name = login_name if enabled else ""
    backend_config.auth.saved_password = password if enabled else ""
    try:
        save_workspace_backend_config(backend_config, config_path=config_path)
    except Exception as exc:  # pragma: no cover - GUI error path
        QMessageBox.warning(None, "Unable to Save Credentials", str(exc))
