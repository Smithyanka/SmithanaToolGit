from __future__ import annotations

from PySide6.QtCore import QTimer, Slot
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QMessageBox, QPushButton, QTextEdit, QVBoxLayout

from smithanatool_qt.tabs.parsers.kakao.shared.auth.manual_cookie import save_manual_cookie_session
from smithanatool_qt.tabs.parsers.kakao.shared.auth.session import cookies_look_logged_in

from .episodes.blocking_flow import BlockingEpisodePickerFlowMixin


class CommonParserRunMixin(BlockingEpisodePickerFlowMixin):
    def _start_worker_common(self, worker) -> None:
        if not self._choose_auth_before_start(worker):
            return
        self._worker = worker
        self._connect_common_worker_signals(worker)
        self._connect_extra_worker_signals(worker)
        self._set_running(True)
        QTimer.singleShot(0, worker.start)

    def _choose_auth_before_start(self, worker) -> bool:
        out_dir = self._worker_out_dir(worker)
        if out_dir and cookies_look_logged_in(out_dir):
            return True

        dlg = QDialog(self)
        dlg.setWindowTitle('Авторизация Kakao')
        layout = QVBoxLayout(dlg)

        btn_paste = QPushButton('Вставить cookies вручную')
        btn_browser = QPushButton('Авторизоваться в браузере')
        btn_cancel = QPushButton('Отмена')
        for btn in (btn_paste, btn_browser, btn_cancel):
            layout.addWidget(btn)

        choice = {'value': 'cancel'}

        def accept_choice(value: str) -> None:
            choice['value'] = value
            dlg.accept()

        btn_paste.clicked.connect(lambda: accept_choice('paste'))
        btn_browser.clicked.connect(lambda: accept_choice('browser'))
        btn_cancel.clicked.connect(dlg.reject)

        if dlg.exec() != QDialog.Accepted:
            return False
        if choice['value'] == 'browser':
            return True
        if choice['value'] != 'paste':
            return False
        return self._prompt_and_save_manual_cookies(worker)

    def _worker_out_dir(self, worker) -> str:
        return str(getattr(getattr(worker, 'cfg', None), 'out_dir', '') or getattr(self, '_out_dir', '') or '')

    def _prompt_and_save_manual_cookies(self, worker) -> bool:
        dlg = QDialog(self)
        dlg.setWindowTitle('Вставить cookies Kakao')
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel('Вставьте строку Cookie для page.kakao.com:'))
        edit = QTextEdit(dlg)
        edit.setAcceptRichText(False)
        edit.setMinimumSize(640, 260)
        layout.addWidget(edit)

        buttons = QDialogButtonBox(dlg)
        btn_login = buttons.addButton('Войти', QDialogButtonBox.AcceptRole)
        btn_cancel = buttons.addButton('Отмена', QDialogButtonBox.RejectRole)
        layout.addWidget(buttons)
        btn_login.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)

        if dlg.exec() != QDialog.Accepted:
            return False

        raw_cookie = edit.toPlainText().strip()
        out_dir = self._worker_out_dir(worker)
        try:
            path = save_manual_cookie_session(out_dir, raw_cookie)
        except Exception as e:
            QMessageBox.warning(self, 'Cookies Kakao', str(e))
            return False

        self._log(f'[OK] Cookies сохранены: {path}')
        return True

    def _connect_common_worker_signals(self, worker) -> None:
        worker.need_login.connect(self._on_need_login)
        worker.log.connect(self._log)
        worker.finished.connect(self._on_finished)
        worker.ui_pick_required.connect(self._on_ui_pick_required)

    def _connect_extra_worker_signals(self, worker) -> None:
        pass

    @Slot()
    def _stop(self):
        worker = getattr(self, '_worker', None)
        if worker:
            worker.stop()
        self._after_stop_requested()

    @Slot()
    def _continue(self):
        worker = getattr(self, '_worker', None)
        if not worker:
            return

        self._before_continue()
        self.btn_continue.setEnabled(False)
        self._resume_worker_after_login(worker)

    def _resume_worker_after_login(self, worker) -> None:
        if hasattr(worker, 'continue_after_login'):
            worker.continue_after_login()
        elif hasattr(worker, 'resume_after_login'):
            worker.resume_after_login()

    def _after_stop_requested(self) -> None:
        pass

    def _before_continue(self) -> None:
        pass

    @Slot()
    def _on_need_login(self):
        self._set_awaiting_login(True)
        self.btn_continue.setEnabled(True)

    def _set_awaiting_login(self, value: bool) -> None:
        pass

    @Slot()
    def _on_finished(self):
        self._log_done_if_needed()
        self._worker = None
        self._set_running(False)

    def _log_done_if_needed(self) -> None:
        self._log('[DONE] Готово.')

    def _set_running(self, running: bool):
        self._is_running = running
        self._set_specific_running_state(running)
        self._set_common_running_state(running)

    def _set_common_running_state(self, running: bool) -> None:
        self.btn_stop.setEnabled(running)
        self.btn_continue.setEnabled(False)
        self._refresh_run_enabled()

    def _set_specific_running_state(self, running: bool) -> None:
        pass
