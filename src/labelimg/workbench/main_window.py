#!/usr/bin/env python
# -*- coding: utf-8 -*-
import os.path
import sys

from concurrent.futures import CancelledError
from html import escape
from types import SimpleNamespace

from PyQt5.QtCore import QDateTime, QEvent, QProcess, QSignalBlocker, QSize, QTimer, Qt
from PyQt5.QtGui import QImage, QImageReader
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QTableWidget, QTableWidgetItem, QVBoxLayout
from labelimg.ui.control_style import ComboBox as QComboBox
from labelimg.ui.input_dialog import InputDialog as QInputDialog

import labelimg.ui.generated_resources  # noqa: F401 - registers Qt resources
from labelimg.ui.presentation import present_dialog, present_table
from labelimg.platform.settings_keys import (
    SETTING_AUTO_CHECK_UPDATES,
    SETTING_HIDE_AT_CROSSHAIR,
    SETTING_PROTECT_SELECTED,
    SETTING_CROSSHAIR_MAGNIFIER,
    SETTING_ANNOTATION_LINE_WIDTH,
    SETTING_ANNOTATION_FONT_SIZE,
    SETTING_LABEL_COLOR_ALGORITHM,
    SETTING_AUTO_SAVE,
    SETTING_DRAW_SQUARE,
    SETTING_FILENAME,
    SETTING_FILE_LIST_SORT_DESCENDING,
    SETTING_FILE_LIST_SORT_KEY,
    SETTING_LABEL_FILE_FORMAT,
    SETTING_LANGUAGE,
    SETTING_LAST_OPEN_DIR,
    SETTING_PAINT_LABEL,
    SETTING_RECENT_FILES,
    SETTING_SAVE_DIR,
    SETTING_SINGLE_CLASS,
    SETTING_WIN_POSE,
    SETTING_WIN_SIZE,
    SETTING_WIN_STATE,
)
from labelimg.ui.actions import (
    set_action_copy,
)
from labelimg.workbench.annotation_panel import update_annotation_summary
from labelimg.localization.runtime import (
    LANGUAGE_NAMES,
    current_language,
    critical as localized_critical,
    localize_dialog_buttons,
    question as localized_question,
    set_language,
    tr,
    warning as localized_warning,
)
from labelimg.canvas.widget import Canvas
from labelimg.annotations.ui.errors import annotation_error_html
from labelimg.annotations.domain.model import (
    AnnotationDocument,
    AnnotationDocumentError,
    YoloClassMappingDeclined,
    AnnotationFormat,
)
from labelimg.annotations.infrastructure.document import image_path_hint
from labelimg.annotations.application.workspace import (
    AnnotationWorkspace,
)
from labelimg.annotations.infrastructure.storage import (
    AnnotationStorageConflict,
    fingerprint_path,
)
from labelimg.ui.window import WindowMixin
from labelimg.platform.text import native_text as ustr
from labelimg.files.ui.list_widget import (
    CURRENT_IMAGE_ROLE,
    FILE_ANNOTATION_STATE_ROLE,
    FILE_PERSISTENCE_FLAGS_ROLE,
    FILE_QUALITY_FINDINGS_ROLE,
    FILE_CATEGORY_LABELS_ROLE,
    FILE_REVIEW_STATE_ROLE,
    FileListItem,
)
from labelimg.workbench.session import (
    TransitionFacts,
    TransitionRequirement,
)
from labelimg.workbench.help_ui import AboutDialog, ShortcutCatalogDialog
from labelimg.workbench.support import (
    APP_NAME,
    document_format_name,
    read_image as read,
)
from labelimg.annotations.ui.workbench_controller import AnnotationActionsMixin
from labelimg.canvas.workbench_controller import CanvasActionsMixin
from labelimg.files.ui.controller import FileActionsMixin
from labelimg.files.ui.loading import DirectoryLoadingMixin
from labelimg.image_tools.ui.controller import ImageToolsActionsMixin
from labelimg.image_tools.ui.display_adjustment import source_token
from labelimg.workbench.recovery_ui import RecoveryActionsMixin

__appname__ = APP_NAME
_UNPREPARED_IMAGE_DATA = object()


class MainWindow(
    AnnotationActionsMixin,
    CanvasActionsMixin,
    FileActionsMixin,
    DirectoryLoadingMixin,
    ImageToolsActionsMixin,
    RecoveryActionsMixin,
    QMainWindow,
    WindowMixin,
):
    FIT_WINDOW, FIT_WIDTH, MANUAL_ZOOM = list(range(3))

    def __init__(self):
        QMainWindow.__init__(self)


    def _annotation_image_data(self, image_key):
        return (
            self.image_data
            if image_key == self.file_path
            else read(image_key, None)
        )

    @property
    def file_path(self):
        return self.workbench_session.image_path

    @property
    def system_trash(self):
        return self._system_trash

    @system_trash.setter
    def system_trash(self, value):
        self._system_trash = value
        if hasattr(self, 'file_operations'):
            self.file_operations.replace_trash_adapter(value)
        if hasattr(self, 'image_processing_transaction'):
            self.image_processing_transaction.replace_trash_adapter(value)

    def change_language(self, language):
        if not set_language(language):
            return
        self.settings[SETTING_LANGUAGE] = current_language()
        self.settings.save()
        self.retranslate_ui()
        self.status(tr(
            'language.changed',
            language=LANGUAGE_NAMES[current_language()],
        ))

    def retranslate_ui(self):
        if not hasattr(self, '_i18n_action_specs'):
            return
        for action, (text_id, tip_id) in self._i18n_action_specs.items():
            set_action_copy(
                action,
                tr(text_id) if text_id is not None else None,
                tr(tip_id) if tip_id is not None else None,
            )
        self.annotation_title.setText(tr('boxLabelText'))
        self.default_category_caption.setText(tr('annotationPanel.defaultCategory'))
        self.edit_button.setText(tr('annotationPanel.edit'))
        self.annotation_selection_label.setText(
            tr('annotationPanel.selected', count=len(self.canvas.selection_snapshot.selected))
        )
        self.diffc_button.setText(tr('useDifficult'))
        self.label_filter.setPlaceholderText(tr('labels.filter'))
        self.label_filter.setToolTip(tr('labels.filterName'))
        self.label_filter.setAccessibleName(tr('labels.filterName'))
        self.restore_near_duplicate_action.setText(
            tr('nearDuplicate.restoreDismissed')
        )
        self.near_duplicate_more_button.setToolTip(
            tr('nearDuplicate.moreActions')
        )
        self.near_duplicate_more_button.setAccessibleName(
            tr('nearDuplicate.moreActions')
        )
        self.label_color_button.setToolTip(tr('labelColor.manage'))
        self.label_color_button.setAccessibleName(tr('labelColor.manage'))
        self.label_color_button.setAccessibleDescription(
            tr('labelColor.manageDetail')
        )
        self.file_list_empty_label.setText(tr('files.noMatch'))
        self.file_list_clear_filter_button.setText(tr('files.clearFilter'))
        self.dock.setWindowTitle(tr('boxLabelText'))
        self.file_dock.setWindowTitle(tr('fileList'))
        from labelimg.workbench.file_panel import retranslate_file_panel
        retranslate_file_panel(self)
        self.update_file_selection_count()
        self.image_quality_dock.setWindowTitle(tr('quality.panelTitle'))
        set_action_copy(
            self.display_adjustment_action,
            tr('displayAdjustment.title'),
            tr('displayAdjustment.openTip'),
        )
        self.display_adjustment_overlay.retranslate_ui()
        set_action_copy(self.actions.labels, tr('showHide'))
        self.menus.file.setTitle(tr('menu_file'))
        self.menus.edit.setTitle(tr('menu_edit'))
        self.menus.image.setTitle(tr('menu_image'))
        self.menus.view.setTitle(tr('menu_view'))
        self.menus.tools.setTitle(tr('menu_tools'))
        self.menus.settings.setTitle(tr('menu_settings'))
        self.menus.help.setTitle(tr('menu_help'))
        self.menus.recentFiles.setTitle(tr('menu_openRecent'))
        self.menus.annotationDirectory.setTitle(
            tr('annotationDirectory.menu')
        )
        self.menus.geometry.setTitle(tr('geometry.menu'))
        self.menus.specializedRepair.setTitle(tr('specializedRepair.menu'))
        self._sync_annotation_directory_ui()
        self.menus.language.setTitle(tr('language.menu'))
        self.menus.labelColorAlgorithm.retranslate_ui()
        self.tools.setWindowTitle(tr('toolbar.canvasTools'))
        self.tools.retranslate_ui()
        self.top_commands.retranslate_ui()
        self.review_control.retranslate_ui()
        self.format_selector.retranslate_ui()
        self.zoom_widget.retranslate_ui()
        self.canvas_status.retranslate_ui()
        for button in (
            self.edit_button,
            self.copy_button,
            self.delete_button,
            self.visibility_button,
        ):
            action = button.defaultAction()
            button.setAccessibleName(action.text().replace('&', ''))
            button.setAccessibleDescription(action.toolTip())
        self.crop_controls.retranslate()
        for language, action in self.language_actions.items():
            action.setChecked(language == current_language())
        self.canvas.refresh_interaction_hint()
        self.update_file_selection_count()
        update_annotation_summary(self, self.label_list.summary_text())
        if hasattr(self, 'annotation_editing'):
            self._sync_annotation_history_ui()
        self.sync_all_annotations_action(
            self.actions.toggleVisibility.isChecked()
        )
        if self.file_list_widget.count():
            self.refresh_file_list_statuses()

    @property
    def default_save_dir(self):
        return self._default_save_dir

    @default_save_dir.setter
    def default_save_dir(self, value):
        self._default_save_dir = value
        if hasattr(self, 'annotation_workspace'):
            self.annotation_workspace.set_save_dir(value)

    def event(self, event):
        if event.type() == QEvent.StatusTip and hasattr(self, 'canvas_status'):
            self.canvas_status.set_hover_message(event.tip())
            event.accept()
            return True
        return super().event(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_Control:
            self.canvas.set_multi_selection_mode(False)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Control:
            self.canvas.set_multi_selection_mode(True)

    def eventFilter(self, watched, event):
        scroll_area = getattr(self, 'scroll_area', None)
        if (
            scroll_area is not None
            and watched is scroll_area.viewport()
            and event.type() == QEvent.Resize
        ):
            self.canvas_viewport_resize_event(event)
        if (
            watched is getattr(self, 'canvas', None)
            and event.type() == QEvent.KeyPress
            and event.key() == Qt.Key_Escape
            and self.canvas.mode in (Canvas.CREATE, Canvas.PAN)
        ):
            if self.canvas.mode == Canvas.CREATE:
                self.canvas.cancel_current_drawing(force=True)
            self.set_edit_mode()
            event.accept()
            return True
        if (
            watched is getattr(self, 'canvas', None)
            and event.type() == QEvent.KeyPress
            and event.key() == Qt.Key_C
            and event.modifiers() == Qt.NoModifier
        ):
            self.enter_crop_mode()
            event.accept()
            return True
        return super(MainWindow, self).eventFilter(watched, event)

    # Support Functions #


    def toggle_actions(self, value=True):
        """Enable/Disable widgets which depend on an opened image."""
        for z in self.actions.zoomActions:
            z.setEnabled(value)
        for action in self.actions.onLoadActive:
            action.setEnabled(value)
        self.review_control.setEnabled(value)
        if value:
            self.actions.selectTool.setChecked(True)
            self._update_fit_width_availability()

    def queue_event(self, function):
        QTimer.singleShot(0, function)

    def status(self, message, delay=5000, *, important=False, source=None):
        if important:
            self.statusBar().show_important_message(message, delay, source=source)
        else:
            self.statusBar().showMessage(message, delay)

    def status_translation(self, message_id, delay=5000, *, important=False, source=None, **values):
        if important:
            self.statusBar().show_important_translation(message_id, delay, source=source, **values)
        else:
            self.status(tr(message_id, **values), delay)

    def reset_state(self, preserve_session=False):
        self._cancel_image_refinement()
        self.cancel_image_navigation()
        self.label_list.clear()
        self.label_filter.clear()
        if not preserve_session:
            self.workbench_session.clear()
        self.image_data = None
        self.image = QImage()
        self.annotation_document = None
        self.canvas.reset_state()
        if hasattr(self, 'display_adjustment_controller'):
            self.display_adjustment_controller.deactivate_image()
            if not preserve_session:
                self.display_adjustment_controller.replace_workspace(None)
        if hasattr(self, 'file_list_widget'):
            self.update_current_file_marker()

    def _begin_workspace_editing_session(self):
        """Apply preferences that intentionally reset for each workspace."""
        self.auto_saving.setChecked(True)
        self.label_color_palette.clear()

    def _is_image_directory_workspace_member(self, image_path):
        if not self.dir_name or not image_path:
            return False
        target = os.path.normcase(os.path.abspath(os.fspath(image_path)))
        return any(
            os.path.normcase(os.path.abspath(os.fspath(candidate))) == target
            for candidate in self.m_img_list
        )

    def _display_adjustment_workspace_key(self, image_path):
        image_path = os.path.abspath(os.fspath(image_path))
        if (
            self.dir_name
            and image_path in self.m_img_list
        ):
            return 'directory:' + os.path.normcase(
                os.path.abspath(self.dir_name)
            )
        return 'image:' + os.path.normcase(image_path)

    def _project_display_adjustment_pixmap(self, pixmap):
        controller = getattr(
            self, 'display_adjustment_controller', None
        )
        if (
            controller is None
            or not self.file_path
            or controller.current_path != os.path.abspath(self.file_path)
        ):
            return
        self.canvas.replace_pixmap(
            pixmap,
            logical_size=self.canvas.pixmap_size,
        )
        self.paint_canvas()

    def _display_adjustment_active_changed(self, active):
        self.display_adjustment_overlay.set_adjustment_active(active)

    def _activate_display_adjustment_source(self, image, image_path):
        return self.display_adjustment_controller.activate_source(
            image,
            image_path,
            self._display_adjustment_workspace_key(image_path),
            source_token(image_path),
        )

    def _load_indexed_image(self, filename, prepared_image=None):
        """Keep the file counter aligned and roll it back after load failure."""
        self.cancel_image_navigation()
        previous_index = self.cur_img_idx
        self.cur_img_idx = self.m_img_list.index(filename)
        loaded = (
            self.load_file(filename)
            if prepared_image is None
            else self.load_file(filename, prepared_image_data=prepared_image)
        )
        if loaded:
            # Publish this frame before another queued key can advance the
            # document. Deferred update() calls can otherwise merge images.
            self.canvas.repaint()
            return True
        self.cur_img_idx = previous_index
        self.update_file_navigation_actions()
        return False

    def current_item(self):
        return self.canvas.selection_snapshot.active

    def add_recent_file(self, file_path):
        if file_path in self.recent_files:
            self.recent_files.remove(file_path)
        elif len(self.recent_files) >= self.max_recent:
            self.recent_files.pop()
        self.recent_files.insert(0, file_path)

    def show_info_dialog(self):
        from labelimg.__init__ import __version__

        AboutDialog(
            __appname__,
            __version__,
            sys.version.split()[0],
            self,
        ).exec_()

    def show_shortcuts_dialog(self):
        ShortcutCatalogDialog(self).exec_()


    # Tzutalin 20160906 : Add file list and dock to move faster

    # Add chris

    # React to canvas signals.


    @staticmethod
    def _resource_key(path):
        return os.path.normcase(os.path.abspath(os.fspath(path)))


    # Callback functions:


    def load_file(
        self,
        file_path=None,
        prepared_image_data=_UNPREPARED_IMAGE_DATA,
        *, prepared_document=_UNPREPARED_IMAGE_DATA,
    ):
        """Load the specified file, or the last opened file if None."""
        self._cancel_image_refinement()
        self.cancel_image_navigation()
        self._directory_initial_selection = None
        previous_file_path = self.file_path
        if prepared_image_data is _UNPREPARED_IMAGE_DATA:
            self.cancel_deferred_image_load()
        if file_path is None:
            file_path = self.settings.get(SETTING_FILENAME)

        # Make sure that filePath is a regular python string, rather than QString
        file_path = ustr(file_path)
        if hasattr(self, 'annotation_editing'):
            self._cancel_annotation_edit_for_navigation()
        if file_path:
            try:
                supplied_format = AnnotationFormat.from_path(file_path)
            except AnnotationDocumentError:
                supplied_format = None
        else:
            supplied_format = None
        if (prepared_document is _UNPREPARED_IMAGE_DATA and supplied_format is None
                and file_path and os.path.isfile(file_path)):
            try:
                self.annotation_workspace.refresh_document_choices(
                    os.path.abspath(file_path)
                )
            except AnnotationDocumentError as error:
                self.error_message(
                    tr('open.annotationTitle'),
                    annotation_error_html(error),
                )
                return False
        if (
            prepared_document is _UNPREPARED_IMAGE_DATA
            and supplied_format is None
            and file_path
            and os.path.isfile(file_path)
            and not self._ensure_active_annotation_choice(
                os.path.abspath(file_path)
            )
        ):
            return False

        # Fix bug: An  index error after select a directory when open a new file.
        unicode_file_path = ustr(file_path)
        unicode_file_path = os.path.abspath(unicode_file_path)
        annotation_path = None
        try:
            annotation_format = AnnotationFormat.from_path(
                unicode_file_path
            )
        except AnnotationDocumentError:
            annotation_format = None
        if annotation_format is not None:
            annotation_path = unicode_file_path
            unicode_file_path = image_path_hint(
                annotation_path
            )
            if unicode_file_path is None:
                annotation_stem = os.path.splitext(annotation_path)[0]
                extensions = [
                    '.%s' % image_format.data().decode("ascii").lower()
                    for image_format in QImageReader.supportedImageFormats()
                ]
                unicode_file_path = next(
                    (
                        annotation_stem + extension
                        for extension in extensions
                        if os.path.isfile(annotation_stem + extension)
                    ),
                    None,
                )
            if unicode_file_path is None:
                self.error_message(
                    tr('open.annotationTitle'),
                    u'<p>%s</p>' % tr('open.imageMissing'),
                )
                return False

        if not unicode_file_path or not os.path.exists(unicode_file_path):
            return False
        if prepared_image_data is _UNPREPARED_IMAGE_DATA:
            prepared_image_data = self._ensure_image_decode_cache().get(
                unicode_file_path
            )
            if prepared_image_data is None:
                if self._requires_async_image_load(unicode_file_path):
                    try:
                        prepared_image_data = self._run_image_preparation(
                            lambda _cancelled: self._ensure_image_decode_cache().load(unicode_file_path))
                    except CancelledError:
                        return False
                    except OSError:
                        prepared_image_data = QImage()
                else:
                    prepared_image_data = read(unicode_file_path, None)
        prepared_image = (
            prepared_image_data
            if isinstance(prepared_image_data, QImage)
            else QImage.fromData(prepared_image_data)
        )
        if prepared_image.isNull():
            self.error_message(
                tr('open.fileTitle'),
                u"<p>%s</p>" % tr(
                    'open.invalidImage', path=unicode_file_path
                ),
            )
            self.status_translation('status.errorReading', detail=unicode_file_path, important=True)
            return False
        if not self._ensure_image_decode_cache().put(
            unicode_file_path, prepared_image
        ):
            self.status_translation('status.errorReading', detail=unicode_file_path, important=True)
            return False
        image_cache = self._ensure_image_decode_cache()
        prepared_fingerprint = image_cache.cached_fingerprint(unicode_file_path, prepared_image)
        if prepared_fingerprint is None:
            def prepare_fingerprint(_cancelled=None):
                return image_cache.prepare_fingerprint(unicode_file_path, prepared_image)
            try:
                prepared_fingerprint = (
                    self._run_image_preparation(prepare_fingerprint)
                    if prepared_image.width() * prepared_image.height() > 4_000_000
                    else prepare_fingerprint()
                )
            except CancelledError:
                return False
            except OSError as error:
                self.error_message(tr('open.fileTitle'), annotation_error_html(error))
                return False
        image_metadata = image_cache.image_metadata(unicode_file_path, prepared_image)
        annotation_image_data = (
            image_metadata if prepared_image.size() != QSize(image_metadata.width(), image_metadata.height())
            else prepared_image_data)
        try:
            prepared_annotation = (
                prepared_document if prepared_document is not _UNPREPARED_IMAGE_DATA
                else self.annotation_workspace.load(
                    annotation_path,
                    unicode_file_path,
                    annotation_image_data,
                )
                if annotation_path is not None
                else self.annotation_workspace.load_for_image(
                    unicode_file_path,
                    annotation_image_data,
                )
            )
        except YoloClassMappingDeclined:
            return False
        except AnnotationDocumentError as error:
            self.error_message(
                tr('open.annotationTitle'),
                annotation_error_html(error),
            )
            return False
        transition_ticket = getattr(
            self, '_workbench_transition_ticket', None
        )
        if (
            previous_file_path
            and os.path.normcase(os.path.abspath(previous_file_path))
            != os.path.normcase(os.path.abspath(unicode_file_path))
            and not self._is_image_directory_workspace_member(
                unicode_file_path
            )
        ):
            self._begin_workspace_editing_session()

        self.reset_state(preserve_session=True)
        self.canvas.setEnabled(False)

        # Tzutalin 20160906 : Add file list and dock to move faster
        # Keep file selection independent from the image being opened.
        if unicode_file_path and self.file_list_widget.count() > 0:
            if unicode_file_path not in self.m_img_list:
                self.file_list_widget.clear()
                self.m_img_list.clear()

        if unicode_file_path and os.path.exists(unicode_file_path):
            # Load image data first and retain it for annotation saving.
            self.image_data = annotation_image_data
            self._loaded_image_fingerprint = prepared_fingerprint
            self.annotation_document = None
            self.canvas.verified = False
            self.canvas.questioned = False
            self.review_control.set_state('unreviewed')

            image = prepared_image
            self.status(tr('status.loaded', name=os.path.basename(unicode_file_path)))
            self.image = image
            if (
                transition_ticket is not None
                and transition_ticket.target == unicode_file_path
            ):
                self.workbench_session.commit_transition(transition_ticket)
            else:
                self.workbench_session.cancel_transition(transition_ticket)
                self.workbench_session.activate(unicode_file_path)
            self._workbench_transition_ticket = None
            self.update_current_file_marker()
            self.canvas.load_pixmap(
                self._activate_display_adjustment_source(
                    image, unicode_file_path
                ),
                logical_size=QSize(image_metadata.width(), image_metadata.height()),
            )
            if prepared_annotation is not None:
                self.set_format(document_format_name(
                    prepared_annotation.annotation_format
                ))
                self.load_annotation_document(prepared_annotation.document)
                self.annotation_workspace.record_document(
                    self.file_path,
                    prepared_annotation.annotation_path,
                    (
                        box.label
                        for box in prepared_annotation.document.boxes
                    ),
                )
            self.set_clean()
            self.canvas.setEnabled(True)
            self.adjust_scale(initial=True)
            self.paint_canvas()
            self.add_recent_file(self.file_path)
            self.toggle_actions(True)
            self._activate_annotation_history(prepared_annotation)
            self.update_file_list_item_status(self.file_path)
            self.refresh_candidate_labels()

            self.update_image_title()
            self.update_file_navigation_actions()
            self.set_edit_mode()

            self.canvas.setFocus(True)
            self._prefetch_adjacent_images()
            self._schedule_image_refinement()
            return True
        return False

    def _confirm_yolo_class_mapping(self, mapping):
        message = tr(
            'annotation.confirmMappingPrompt',
            dataset_root=mapping.dataset_root,
            class_list_path=mapping.source,
            classes='\n'.join('%s: %s' % (index, name) for index, name in enumerate(mapping.names)),
        )
        return localized_question(
            self,
            tr('annotation.confirmMappingTitle'),
            escape(message).replace('\n', '<br>'),
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        ) == QMessageBox.Yes

    def _ensure_active_annotation_choice(self, image_path, force=False, workspace=None):
        workspace = workspace or self.annotation_workspace
        choices = workspace.document_choices(image_path)
        if (
            len(choices) < 2
            or (
                not force
                and workspace.active_document_path(image_path)
            )
        ):
            return True
        labels = [
            '%s  |  %s  |  %s'
            % (
                choice.annotation_format.display_name,
                choice.annotation_path,
                QDateTime.fromMSecsSinceEpoch(
                    choice.modified_ns // 1_000_000
                ).toString(Qt.ISODate),
            )
            for choice in choices
        ]
        selected, accepted = QInputDialog.getItem(
            self,
            tr('open.chooseDocument'),
            tr('open.chooseDocumentPrompt'),
            labels,
            0,
            False,
        )
        if not accepted:
            return False
        index = labels.index(selected)
        workspace.select_active_document(
            image_path,
            choices[index].annotation_path,
        )
        return True

    def update_image_title(self):
        if self.file_path:
            self.setWindowTitle('%s %s %s' % (
                __appname__, self.file_path, self.counter_str(),
            ))
        else:
            self.setWindowTitle(__appname__)

    def counter_str(self):
        """
        Converts image counter to string representation.
        """
        return '[{} / {}]'.format(self.cur_img_idx + 1, self.img_count)


    def closeEvent(self, event):
        if not self.finish_deferred_image_loads():
            event.ignore()
            self.status(tr('status.imageLoadingBusy'))
            return
        if (
            self.annotation_persistence.conflicts
            and not self._resolve_conflicts_for_close()
        ):
            event.ignore()
            return
        if not self.may_continue():
            event.ignore()
            return
        if not self.finish_directory_loads():
            event.ignore()
            self.status(tr('status.imageLoadingBusy'))
            return
        if (
            self._image_quality_thread is not None
            and self._image_quality_thread.isRunning()
        ):
            self._image_quality_worker.cancel()
            self._image_quality_thread.quit()
            if not self._image_quality_thread.wait(5000):
                event.ignore()
                self.status(tr('quality.busy'))
                return
        self.display_adjustment_controller.shutdown()
        self.shutdown_image_decode_cache()
        settings = self.settings
        # If it loads images from dir, don't load it at the beginning
        if self.dir_name is None:
            settings[SETTING_FILENAME] = self.file_path if self.file_path else ''
        else:
            settings[SETTING_FILENAME] = ''

        settings[SETTING_WIN_SIZE] = self.size()
        settings[SETTING_WIN_POSE] = self.pos()
        settings[SETTING_WIN_STATE] = self.saveState()
        settings[SETTING_RECENT_FILES] = self.recent_files
        if self.default_save_dir and os.path.exists(self.default_save_dir):
            settings[SETTING_SAVE_DIR] = ustr(self.default_save_dir)
        else:
            settings[SETTING_SAVE_DIR] = ''

        if self.last_open_dir and os.path.exists(self.last_open_dir):
            settings[SETTING_LAST_OPEN_DIR] = self.last_open_dir
        else:
            settings[SETTING_LAST_OPEN_DIR] = ''

        settings[SETTING_AUTO_SAVE] = self.auto_saving.isChecked()
        settings[SETTING_AUTO_CHECK_UPDATES] = (
            self.auto_update_check.isChecked()
        )
        settings[SETTING_SINGLE_CLASS] = self.single_class_mode.isChecked()
        settings[SETTING_PAINT_LABEL] = self.display_label_option.isChecked()
        settings[SETTING_DRAW_SQUARE] = self.draw_squares_option.isChecked()
        settings[SETTING_HIDE_AT_CROSSHAIR] = self.hide_at_crosshair_option.isChecked()
        settings[SETTING_PROTECT_SELECTED] = self.protect_selected_option.isChecked()
        settings[SETTING_CROSSHAIR_MAGNIFIER] = self.magnifier_option.isChecked()
        settings[SETTING_ANNOTATION_LINE_WIDTH] = self.canvas.annotation_line_width
        settings[SETTING_ANNOTATION_FONT_SIZE] = self.canvas.annotation_font_size
        settings[SETTING_LABEL_COLOR_ALGORITHM] = self.label_color_palette.algorithm
        settings[SETTING_LABEL_FILE_FORMAT] = self.annotation_format
        settings[SETTING_FILE_LIST_SORT_KEY] = (
            self.file_list_controls.state.sort_key
        )
        settings[SETTING_FILE_LIST_SORT_DESCENDING] = (
            self.file_list_controls.state.descending
        )
        settings[SETTING_LANGUAGE] = current_language()
        self.update_ui.close()
        if getattr(self, '_reset_settings_on_close', False):
            settings.reset()
        else:
            settings.save()

    def _resolve_conflicts_for_close(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr('conflict.resolveTitle'))
        layout = QVBoxLayout(dialog)
        conflicts = list(self.annotation_persistence.conflicts.values())
        context = QHBoxLayout()
        count = QLabel(tr('ui.conflicts.count', count=len(conflicts)))
        count.setToolTip(tr('conflict.resolvePrompt'))
        context.addWidget(count, 1)
        layout.addLayout(context)
        table = QTableWidget(len(conflicts), 2, dialog)
        table.setHorizontalHeaderLabels((
            tr('conflict.resource'),
            tr('conflict.resolution'),
        ))
        choices = []
        for row, conflict in enumerate(conflicts):
            item = QTableWidgetItem(conflict.resource)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            table.setItem(row, 0, item)
            combo = QComboBox(table)
            combo.addItems(
                (
                    tr('common.choose'),
                    tr('conflict.loadExternal'),
                    tr('conflict.overwriteExternal'),
                )
            )
            table.setCellWidget(row, 1, combo)
            choices.append(combo)
        table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(table)
        apply_to_all = QComboBox(dialog)
        apply_to_all.addItems(
            (
                tr('conflict.applyAll'),
                tr('conflict.loadAll'),
                tr('conflict.overwriteAll'),
            )
        )
        context.addWidget(apply_to_all)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel,
            dialog,
        )
        localize_dialog_buttons(buttons)
        ok_button = buttons.button(QDialogButtonBox.Ok)
        ok_button.setEnabled(False)

        def update_ok():
            ok_button.setEnabled(
                all(combo.currentIndex() > 0 for combo in choices)
            )

        for combo in choices:
            combo.currentIndexChanged.connect(update_ok)

        def apply_resolution(index):
            if index <= 0:
                return
            for combo in choices:
                combo.setCurrentIndex(index)

        apply_to_all.currentIndexChanged.connect(apply_resolution)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(700, 300)
        present_dialog(dialog, primary=ok_button, scroll=True, icon="status-conflict")
        present_table(table, path_columns=(0,), stretch_path=True)
        if dialog.exec_() != QDialog.Accepted:
            return False

        for conflict, combo in zip(conflicts, choices):
            if combo.currentIndex() == 1:
                if not self._load_external_resource_conflict(conflict):
                    return False
            else:
                if not self._overwrite_resource_conflict(conflict):
                    return False
        return True

    def _load_external_resource_conflict(self, conflict):
        affected = tuple(conflict.image_keys)
        dirty_count = sum(
            1
            for image_key in affected
            if self.annotation_editing.has_image(image_key)
            and self.annotation_editing.view_image(
                image_key, touch=False
            ).dirty
        )
        if conflict.affected_count > 1 or dirty_count > 1:
            answer = localized_question(
                self,
                tr('conflict.loadSharedTitle'),
                tr(
                    'conflict.loadShared',
                    images=conflict.affected_count,
                    dirty=dirty_count,
                ),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return False
        try:
            image_resource = any(
                self._resource_key(image_key)
                == self._resource_key(conflict.resource)
                for image_key in affected
            )
            prepared = []
            external_images = {}
            if (
                not image_resource
                and conflict.resource.lower().endswith('.json')
            ):
                self.annotation_workspace.validate_create_ml_resource(
                    conflict.resource
                )
            for image_key in affected:
                if not self.annotation_editing.has_image(image_key):
                    continue
                view = self.annotation_editing.view_image(
                    image_key, touch=False
                )
                if image_resource:
                    image_data = read(image_key, None)
                    image = (
                        image_data
                        if isinstance(image_data, QImage)
                        else QImage.fromData(image_data)
                    )
                    if image.isNull():
                        raise AnnotationDocumentError(
                            'External image is not readable: %s'
                            % image_key
                        )
                    external_images[image_key] = image
                    prepared.append((image_key, view, None))
                    continue
                if self._resource_key(conflict.resource) not in (
                    self.annotation_persistence.resource_keys_for(view)
                ):
                    continue
                image_data = (
                    self.image_data
                    if image_key == self.file_path
                    else read(image_key, None)
                )
                if os.path.isfile(view.current_target):
                    loaded = self.annotation_workspace.load(
                        view.current_target,
                        image_key,
                        image_data,
                    )
                else:
                    loaded = SimpleNamespace(
                        annotation_path=view.current_target,
                        annotation_format=AnnotationFormat.from_path(
                            view.current_target
                        ),
                        document=AnnotationDocument(
                            image_path=image_key,
                            image_data=image_data,
                        ),
                    )
                prepared.append((image_key, view, loaded))

            external_key = self._resource_key(conflict.resource)
            external_fingerprint = fingerprint_path(
                conflict.resource
            )
            external_content = None
            if external_fingerprint.exists:
                with open(conflict.resource, 'rb') as resource_file:
                    external_content = resource_file.read()
            current_item = next(
                (
                    item
                    for item in prepared
                    if item[0] == self.file_path
                ),
                None,
            )
            if current_item is not None and not image_resource:
                image_key, view, loaded = current_item
                old_snapshot = view.snapshot
                try:
                    self.clear_current_labels()
                    self.load_annotation_document(loaded.document)
                    self._rebase_current_history(view.current_target, loaded)
                except Exception as commit_error:
                    try:
                        self.annotation_scene.project(
                            self._history_projection_request(
                                old_snapshot,
                                direction='load-external-rollback',
                                preserve_selection=True,
                            )
                        )
                    except Exception as rollback_error:
                        self._annotation_projection_degraded(
                            image_key,
                            commit_error,
                            rollback_error,
                        )
                    raise
                self.annotation_persistence.release(view)

            for image_key, view, _loaded in prepared:
                if _loaded is not None:
                    self.annotation_workspace.record_document(
                        image_key,
                        _loaded.annotation_path,
                        (box.label for box in _loaded.document.boxes),
                    )
                if image_key == self.file_path and not image_resource:
                    continue
                self.annotation_persistence.release(view)
                self.annotation_editing.remove_images((image_key,))
                self.annotation_scene.forget_image(image_key)
            if image_resource and current_item is not None:
                if not self.load_file(
                    current_item[0],
                    prepared_image_data=external_images[current_item[0]],
                ):
                    raise AnnotationDocumentError(
                        'External image could not be loaded: %s' % current_item[0]
                    )

            self.annotation_workspace.apply_transaction_resources(
                {external_key: external_fingerprint},
                {external_key: external_content},
            )
        except Exception as error:
            self.error_message(
                tr('conflict.resolveFailed'),
                annotation_error_html(error),
            )
            return False
        self.annotation_persistence.clear_conflicts((conflict.resource,))
        self.refresh_candidate_labels()
        self.refresh_file_list_statuses()
        self._watch_current_annotation_document()
        return True

    def _overwrite_resource_conflict(self, conflict):
        if any(
            self._resource_key(image_key)
            == self._resource_key(conflict.resource)
            for image_key in conflict.image_keys
        ):
            self.error_message(
                tr('conflict.imageTitle'),
                '<p>%s</p>' % tr('conflict.imageChanged'),
            )
            return False
        affected_views = [
            self.annotation_editing.view_image(
                image_key, touch=False
            )
            for image_key in conflict.image_keys
            if self.annotation_editing.has_image(image_key)
        ]
        dirty_views = [view for view in affected_views if view.dirty]
        if conflict.affected_count > 1 or len(dirty_views) > 1:
            answer = localized_question(
                self,
                tr('conflict.overwriteSharedTitle'),
                tr(
                    'conflict.overwriteShared',
                    images=conflict.affected_count,
                    dirty=len(dirty_views),
                ),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return False
        outcome = self.annotation_persistence.overwrite_conflict(
            conflict.resource, self.annotation_format
        )
        if not outcome.ok:
            self.error_message(
                tr('conflict.saveFailed'),
                '<p>%s</p>' % outcome.failure.error,
            )
            return False
        if outcome.saved:
            self.invalidate_directory_load_for_file_operation()
        for receipt in outcome.saved:
            saved = receipt.workspace_save
            if receipt.image_key == self.file_path:
                self.annotation_document = saved.document
            self.update_file_list_item_status(receipt.image_key)
        self.refresh_file_list_statuses()
        return outcome.saved_by_image.get(self.file_path, True)

    def load_recent(self, filename):
        if self.may_continue():
            self.load_file(filename)


    def _sync_annotation_directory_ui(self):
        if hasattr(self, 'actions') and hasattr(self.actions, 'cleanupAnnotations'):
            self.sync_workspace_tool_actions()
        if not hasattr(self, 'annotation_directory_label'):
            return
        custom_dir = ustr(self.default_save_dir or '')
        if custom_dir:
            name = os.path.basename(os.path.normpath(custom_dir)) or custom_dir
            status_text = tr(
                'annotationDirectory.statusCustom',
                name=name,
            )
            current_text = tr(
                'annotationDirectory.currentCustom',
                name=name,
            )
            tooltip = os.path.abspath(custom_dir)
        else:
            status_text = tr('annotationDirectory.statusImage')
            current_text = tr('annotationDirectory.currentImage')
            image_directory = (
                getattr(self, 'dir_name', None)
                or (
                    os.path.dirname(getattr(self, 'file_path', ''))
                    if getattr(self, 'file_path', '')
                    else ''
                )
            )
            tooltip = (
                os.path.abspath(image_directory)
                if image_directory
                else tr('annotationDirectory.imageTooltip')
            )
        self.annotation_directory_label.setText(status_text)
        self.annotation_directory_label.setToolTip(tooltip)
        self.annotation_directory_bar.setToolTip(tooltip)
        self.annotation_directory_bar.setAccessibleName(status_text)
        self.annotation_directory_bar.setAccessibleDescription(tr('changeSaveDir'))
        if hasattr(self, 'actions') and hasattr(
            self.actions,
            'annotationDirectoryCurrent',
        ):
            self.actions.annotationDirectoryCurrent.setText(current_text)
            self.actions.useImageDirectory.setEnabled(bool(custom_dir))
        self._sync_annotation_target_ui()

    def _annotation_directory_is_current(self, directory):
        selected = os.path.normcase(os.path.abspath(directory)) if directory else None
        current = os.path.normcase(os.path.abspath(self.default_save_dir)) if self.default_save_dir else None
        return selected == current

    def _refresh_annotation_directory_index(self, indexed=None):
        """Refresh stored statuses without replacing the workspace editing session."""
        try:
            if indexed is None:
                indexed = AnnotationWorkspace(
                    save_dir=self.default_save_dir, image_dir=self.dir_name,
                )
                directory = self.default_save_dir or self.dir_name
                if directory and os.path.isdir(directory):
                    indexed.scan(directory)
            self.annotation_workspace.adopt_index(indexed)
        except YoloClassMappingDeclined:
            return False
        except AnnotationDocumentError as error:
            self.error_message(tr('error.changeAnnotationDir'), annotation_error_html(error))
            return False
        if self.file_path:
            self._process_external_annotation_change()
        elif self.m_img_list and not getattr(self, '_deferred_image_load_path', None):
            index = min(max(self.cur_img_idx, 0), len(self.m_img_list) - 1)
            if not self.load_file(self.m_img_list[index]):
                self.refresh_file_list_statuses()
                return False
        self.refresh_candidate_labels()
        self.refresh_file_list_statuses()
        self._sync_annotation_directory_ui()
        return True

    def _switch_annotation_directory(self, directory):
        if self._annotation_directory_is_current(directory):
            return self._refresh_annotation_directory_index()
        if not self.may_continue():
            return False
        directory = os.path.abspath(directory) if directory else None
        scan_directory = (
            directory
            or self.dir_name
            or (os.path.dirname(self.file_path) if self.file_path else None)
        )
        replacement = AnnotationWorkspace(
            save_dir=directory, image_dir=self.dir_name,
            confirm_yolo_mapping=self._confirm_yolo_class_mapping,
        )
        try:
            if scan_directory and os.path.isdir(scan_directory):
                replacement.scan(scan_directory)
                replacement.confirm_index_mappings()
            if self.file_path and not self._ensure_active_annotation_choice(
                self.file_path, workspace=replacement
            ):
                return False
            loaded = (
                replacement.load_for_image(
                    self.file_path,
                    self.image_data,
                )
                if self.file_path
                else None
            )
        except YoloClassMappingDeclined:
            return False
        except Exception as error:
            self.error_message(
                tr('error.changeAnnotationDir'),
                annotation_error_html(error),
            )
            return False
        self.annotation_persistence.clear_conflicts(
            tuple(self.annotation_persistence.conflicts)
        )
        self.annotation_persistence.replace_workspace(replacement)
        self.annotation_workspace = replacement
        self.review_state_transaction.replace_workspace(replacement)
        self.label_replacement.replace_workspace(replacement)
        self.file_operations.replace_workspace(replacement)
        self.image_processing.replace_workspace(replacement)
        self._default_save_dir = directory
        for label in replacement.candidate_labels:
            if label not in self.label_hist:
                self.label_hist.append(label)
        self.annotation_editing.clear_workspace()
        self.annotation_scene.clear_workspace()
        self.clear_near_duplicate_session()
        self.file_operations.clear_recovery()
        self.image_processing.clear_recovery()
        self._begin_workspace_editing_session()
        if self.file_path:
            self.clear_current_labels()
            if loaded is not None:
                self.set_format(
                    document_format_name(loaded.annotation_format)
                )
                self.load_annotation_document(loaded.document)
            else:
                self.canvas.verified = False
                self.canvas.questioned = False
            self._activate_annotation_history(loaded)
        self.refresh_candidate_labels()
        self.refresh_file_list_statuses()
        self._sync_annotation_directory_ui()
        return True

    def commit_indexed_annotation_directory(self, directory, replacement):
        """Atomically install an annotation workspace built off the UI thread."""
        if self._annotation_directory_is_current(directory):
            return self._refresh_annotation_directory_index(replacement)
        if not self.may_continue():
            return False
        replacement.confirm_yolo_mapping = self._confirm_yolo_class_mapping
        try:
            replacement.confirm_index_mappings()
            if self.file_path and not self._ensure_active_annotation_choice(
                self.file_path, workspace=replacement
            ):
                return False
            loaded = (
                replacement.load_for_image(self.file_path, self.image_data)
                if self.file_path else None
            )
        except YoloClassMappingDeclined:
            return False
        except Exception as error:
            self.error_message(
                tr('error.changeAnnotationDir'), annotation_error_html(error)
            )
            return False
        self.annotation_persistence.clear_conflicts(
            tuple(self.annotation_persistence.conflicts)
        )
        self.annotation_persistence.replace_workspace(replacement)
        self.annotation_workspace = replacement
        self.review_state_transaction.replace_workspace(replacement)
        self.label_replacement.replace_workspace(replacement)
        self.file_operations.replace_workspace(replacement)
        self.image_processing.replace_workspace(replacement)
        self._default_save_dir = directory
        for label in replacement.candidate_labels:
            if label not in self.label_hist:
                self.label_hist.append(label)
        self.annotation_editing.clear_workspace()
        self.annotation_scene.clear_workspace()
        self.clear_near_duplicate_session()
        self.file_operations.clear_recovery()
        self.image_processing.clear_recovery()
        self._begin_workspace_editing_session()
        if self.file_path:
            self.clear_current_labels()
            if loaded is not None:
                self.set_format(document_format_name(loaded.annotation_format))
                self.load_annotation_document(loaded.document)
            else:
                self.canvas.verified = False
                self.canvas.questioned = False
            self._activate_annotation_history(loaded)
        self.refresh_candidate_labels()
        self.refresh_file_list_statuses()
        self._sync_annotation_directory_ui()
        return True

    def change_save_dir_dialog(self, _value=False):
        if self.default_save_dir is not None:
            path = ustr(self.default_save_dir)
        else:
            path = '.'

        dir_path = ustr(QFileDialog.getExistingDirectory(self,
                                                         tr('dialog.saveDirectory', app=__appname__), path,  QFileDialog.ShowDirsOnly
                                                         | QFileDialog.DontResolveSymlinks))

        if dir_path is not None and len(dir_path) > 1:
            dir_path = os.path.abspath(dir_path)
            switched = (
                self.start_annotation_directory_load(dir_path)
                if self.isVisible()
                else self._switch_annotation_directory(dir_path)
            )
            if switched:
                self.status(tr(
                    'status.saveDirectoryChanged',
                    path=self.default_save_dir,
                ))
                self.statusBar().show()

    def use_image_directory_for_annotations(self, _value=False):
        if not self.default_save_dir:
            return
        switched = (
            self.start_annotation_directory_load(None)
            if self.isVisible()
            else self._switch_annotation_directory(None)
        )
        if switched:
            self.status(
                tr('status.annotationDirectoryUsesImage')
            )
            self.statusBar().show()

    def open_annotation_dialog(self, _value=False):
        if self.file_path is None:
            self.status(tr('status.selectImage'))
            self.statusBar().show()
            return
        if not self.may_continue():
            return

        path = os.path.dirname(ustr(self.file_path))\
            if self.file_path else '.'
        filters = tr('dialog.annotationFilter', patterns=' '.join(
            '*%s' % annotation_format.extension
            for annotation_format in AnnotationFormat
        ))
        filename = ustr(
            QFileDialog.getOpenFileName(
                self,
                tr('dialog.chooseAnnotation', app=__appname__),
                path,
                filters,
            )
        )
        if filename and isinstance(filename, (tuple, list)):
            filename = filename[0]
        if filename:
            self.load_annotation_by_filename(filename)

    def open_dir_dialog(self, _value=False, dir_path=None, silent=False):
        if not self.may_continue():
            return

        default_open_dir_path = dir_path if dir_path else '.'
        if self.last_open_dir and os.path.exists(self.last_open_dir):
            default_open_dir_path = self.last_open_dir
        else:
            default_open_dir_path = os.path.dirname(self.file_path) if self.file_path else '.'
        if silent != True:
            target_dir_path = ustr(QFileDialog.getExistingDirectory(self,
                                                                    tr('dialog.openDirectory', app=__appname__), default_open_dir_path,
                                                                    QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks))
        else:
            target_dir_path = ustr(default_open_dir_path)
        self.last_open_dir = target_dir_path
        if self.isVisible():
            self.start_directory_load(target_dir_path)
        else:
            self.import_dir_images(target_dir_path)

    def _prepare_directory_selection(self, workspace, image_paths, initial_index):
        """Validate a usable selection before releasing the previous session."""
        try:
            workspace.confirm_index_mappings()
        except YoloClassMappingDeclined:
            return None
        if not image_paths:
            return 0, None, None
        cache = self._ensure_image_decode_cache()
        first = min(max(initial_index, 0), len(image_paths) - 1)
        error = None
        for offset in range(len(image_paths)):
            index = (first + offset) % len(image_paths)
            path = image_paths[index]
            try:
                image = (
                    self._run_image_preparation(lambda _cancelled: cache.load(path))
                    if self._requires_async_image_load(path) else cache.load(path)
                )
                if image is None or image.isNull():
                    continue
                workspace.refresh_document_choices(path)
                if not self._ensure_active_annotation_choice(path, workspace=workspace):
                    return None
                workspace.confirm_image_class_mapping(path)
                document = workspace.load_for_image(path, cache.image_metadata(path, image))
                return index, image, document
            except (CancelledError, YoloClassMappingDeclined):
                return None
            except AnnotationDocumentError as exc:
                error = exc
            except OSError:
                continue
        if error is not None:
            self.error_message(tr('open.annotationTitle'), annotation_error_html(error))
            if not self.file_path and not self.m_img_list:
                # Keep invalid rows available for diagnosis on an empty workbench.
                return first, None, None
        else:
            self.error_message(tr('open.fileTitle'), tr('open.invalidImage', path=image_paths[first]))
        return None

    def import_dir_images(self, dir_path, initial_index=0):
        if not self.may_continue() or not dir_path:
            return

        changing_workspace = (
            self.dir_name is None
            or os.path.abspath(self.dir_name)
            != os.path.abspath(dir_path)
        )
        image_paths = self.scan_all_images(dir_path)
        staged = AnnotationWorkspace(
            save_dir=self.default_save_dir, image_dir=dir_path,
            confirm_yolo_mapping=self._confirm_yolo_class_mapping,
        )
        if not changing_workspace:
            staged.inherit_mapping_approvals(self.annotation_workspace)
        annotation_directory = self.default_save_dir or dir_path
        if annotation_directory and os.path.isdir(annotation_directory):
            staged.scan(annotation_directory)
        # Validate in the same order used by the final list. A damaged file at
        # the head of a descending or state sort may not be first on disk.
        state = self.file_list_controls.state
        if state.sort_key != 'name' or state.descending:
            def stored_status(path):
                return staged.row_details(path)[0]

            def annotation_state(path):
                if state.sort_key != 'annotation':
                    return 'unannotated'
                status = stored_status(path)
                return 'invalid' if status.invalid else 'annotated' if status.has_annotations else 'unannotated'

            def review_state(path):
                if state.sort_key != 'review':
                    return 'unreviewed'
                status = stored_status(path)
                return 'questioned' if status.questioned else 'verified' if status.verified else 'unreviewed'

            image_paths = state.project(
                image_paths, dir_path, annotation_state, review_state, lambda _path: (),
                include_advanced_filters=False,
            ).ordered_paths
        selection = self._prepare_directory_selection(staged, image_paths, initial_index)
        if selection is None:
            return False
        initial_index, prepared_image, prepared_document = selection
        self.workbench_session.commit_transition(
            self._workbench_transition_ticket
        )
        if changing_workspace:
            self.display_adjustment_controller.replace_workspace(
                'directory:' + os.path.normcase(os.path.abspath(dir_path))
            )
            self.annotation_persistence.clear_conflicts(
                tuple(self.annotation_persistence.conflicts)
            )
            self.annotation_editing.clear_workspace()
            self.annotation_scene.clear_workspace()
            self.clear_near_duplicate_session()
            self.file_operations.clear_recovery()
            self.image_processing.clear_recovery()
            self.file_list_controls.clear_all_conditions(emit=False)
            self._begin_workspace_editing_session()
        if changing_workspace:
            self.annotation_persistence.replace_workspace(staged)
            self.annotation_workspace = staged
            self.review_state_transaction.replace_workspace(staged)
            self.label_replacement.replace_workspace(staged)
            self.file_operations.replace_workspace(staged)
            self.image_processing.replace_workspace(staged)
        else:
            self.annotation_workspace.inherit_mapping_approvals(staged)
            self.annotation_workspace.adopt_index(staged)
        self.last_open_dir = dir_path
        self.dir_name = dir_path
        self.annotation_workspace.set_image_dir(dir_path)
        self._sync_annotation_directory_ui()
        self.refresh_candidate_labels()
        from labelimg.image_tools.domain.quality import ImageQualityPolicy
        self.image_quality_results.update(
            self.image_quality_cache.summaries(
                image_paths, ImageQualityPolicy.standard()
            )
        )
        self.populate_file_list(image_paths)
        self._ensure_image_decode_cache().prepare_directory(image_paths)

        if self.img_count and prepared_image is not None:
            target = image_paths[initial_index]
            self.cur_img_idx = self.m_img_list.index(target)
            self.load_file(target, prepared_image, prepared_document=prepared_document)
        else:
            self.cur_img_idx = 0
            self.reset_state(preserve_session=True)
            self.set_clean()
            self.toggle_actions(False)
            self.canvas.setEnabled(False)
            self.actions.saveAs.setEnabled(False)

    def commit_discovered_directory(
        self, dir_path, image_paths, initial_index=0
    ):
        """Commit directory-ready state without waiting for annotation index."""
        if not self.may_continue() or not dir_path:
            return False
        changing_workspace = (
            self.dir_name is None
            or os.path.abspath(self.dir_name) != os.path.abspath(dir_path)
        )
        replacement = AnnotationWorkspace(
            save_dir=self.default_save_dir, image_dir=dir_path,
            confirm_yolo_mapping=self._confirm_yolo_class_mapping,
        ) if changing_workspace else self.annotation_workspace
        selection = self._prepare_directory_selection(replacement, image_paths, initial_index)
        if selection is None:
            return False
        initial_index, prepared_image, prepared_document = selection
        self.workbench_session.commit_transition(
            self._workbench_transition_ticket
        )
        if changing_workspace:
            self.display_adjustment_controller.replace_workspace(
                'directory:' + os.path.normcase(os.path.abspath(dir_path))
            )
            self.annotation_persistence.clear_conflicts(
                tuple(self.annotation_persistence.conflicts)
            )
            self.annotation_persistence.replace_workspace(replacement)
            self.annotation_workspace = replacement
            self.review_state_transaction.replace_workspace(replacement)
            self.label_replacement.replace_workspace(replacement)
            self.file_operations.replace_workspace(replacement)
            self.image_processing.replace_workspace(replacement)
            self.annotation_editing.clear_workspace()
            self.annotation_scene.clear_workspace()
            self.clear_near_duplicate_session()
            self.file_operations.clear_recovery()
            self.image_processing.clear_recovery()
            self.file_list_controls.clear_all_conditions(emit=False)
            self._begin_workspace_editing_session()
        self.last_open_dir = dir_path
        self.dir_name = dir_path
        self.annotation_workspace.set_image_dir(dir_path)
        self._sync_annotation_directory_ui()
        from labelimg.image_tools.domain.quality import ImageQualityPolicy
        self.image_quality_results.update(
            self.image_quality_cache.summaries(
                image_paths, ImageQualityPolicy.standard()
            )
        )
        initial_paths = tuple(image_paths[:64])
        self.populate_file_list(initial_paths, indexed=False)
        all_paths = tuple(image_paths)
        self.m_img_list = list(all_paths)
        self.img_count = len(all_paths)
        if len(all_paths) <= 256:
            self._ensure_image_decode_cache().prepare_directory(all_paths)
        from labelimg.files import FileListProjection
        self._file_list_projection = FileListProjection(
            os.path.abspath(self.dir_name),
            self.file_list_controls.state.projection_query(False),
            (),
            all_paths,
            all_paths,
        )
        if self.file_list_controls.state.search_active:
            self.apply_file_list_view(scroll_current=False)
        if self.img_count and prepared_image is not None:
            target = image_paths[initial_index]
            self.cur_img_idx = self.m_img_list.index(target)
            self.load_file(target, prepared_image, prepared_document=prepared_document)
        else:
            self.cur_img_idx = 0
            self.reset_state(preserve_session=True)
            self.set_clean()
            self.toggle_actions(False)
            self.canvas.setEnabled(False)
            self.actions.saveAs.setEnabled(False)
        return len(initial_paths)

    def _file_list_item(self, image_path, indexed=True):
        from labelimg.image_tools import quality_finding_text
        if indexed:
            annotation_state, review_state, persistence_flags, labels = (
                self.file_workspace_state(image_path, include_labels=True)
            )
        else:
            annotation_state = 'unannotated'
            review_state = 'unreviewed'
            persistence_flags = ()
        item = FileListItem(self.file_list_item_text(image_path))
        item.setData(Qt.UserRole, image_path)
        item.setData(FILE_ANNOTATION_STATE_ROLE, annotation_state)
        item.setData(FILE_REVIEW_STATE_ROLE, review_state)
        item.setData(FILE_PERSISTENCE_FLAGS_ROLE, persistence_flags)
        item.setData(FILE_CATEGORY_LABELS_ROLE,
                     tuple(labels) if indexed else ())
        quality_result = self._quality_result_for_path(image_path)
        item.setData(
            FILE_QUALITY_FINDINGS_ROLE,
            tuple({
                'code': finding.code,
                'severity': finding.severity,
                'explanation': quality_finding_text(finding),
            } for finding in quality_result.findings)
            if quality_result is not None else (),
        )
        item.setData(CURRENT_IMAGE_ROLE, image_path == self.file_path)
        item.setToolTip(image_path)
        return item

    def _index_image_stems(self, paths, *, append=False):
        if not append:
            self._images_by_stem = {}
        for path in paths:
            stem = os.path.splitext(os.path.basename(path))[0].casefold()
            self._images_by_stem.setdefault(stem, set()).add(path)

    def append_file_list_rows(self, image_paths, indexed=False):
        first = self.file_list_widget.count()
        items = [
            self._file_list_item(path, indexed=indexed)
            for path in image_paths
        ]
        self.file_list_widget.addItems(items)
        for offset, path in enumerate(image_paths):
            self._file_row_by_path[path] = first + offset
        self._index_image_stems(image_paths, append=True)
        state = self.file_list_controls.state
        if state.search_active or state.sort_key != 'name' or state.descending:
            self.apply_file_list_view(scroll_current=False)
        return len(items)

    def populate_file_list(
        self, image_paths, indexed=True, preserve_query=False
    ):
        query = (
            self.file_list_controls.state.query
            if preserve_query and hasattr(self, 'file_list_controls')
            else None
        )
        blocker = QSignalBlocker(self.file_list_widget)
        self.file_list_widget.clear()
        self.m_img_list = list(image_paths)
        self._index_image_stems(self.m_img_list)
        self._file_row_by_path = {
            path: index for index, path in enumerate(self.m_img_list)
        }
        self.img_count = len(self.m_img_list)
        items = [self._file_list_item(path, indexed=indexed)
                 for path in self.m_img_list]
        self.file_list_widget.setItems(items)
        del blocker
        if indexed:
            if query is not None:
                self.file_list_controls.state.set_search(query.text)
                self.file_list_controls.state.set_filter(
                    annotation=query.annotation,
                    review=query.review,
                    alert=query.alert,
                    quality=query.quality,
                )
            self.file_list_controls.set_index_complete(True)
            self.apply_file_list_view(scroll_current=False, resort=True)
        else:
            from labelimg.files import FileListProjection
            paths = tuple(self.m_img_list)
            self._file_list_projection = FileListProjection(
                os.path.abspath(self.dir_name) if self.dir_name else None,
                self.file_list_controls.state.projection_query(False),
                (),
                paths,
                paths,
            )
            self.file_list_controls.set_index_complete(False)
            self.file_list_controls.set_workspace_available(bool(paths))
            self.file_list_stack.setCurrentWidget(self.file_list_widget)
            self.update_current_file_marker()


    def open_prev_image(self, _value=False):
        if self.img_count <= 0:
            return

        if self.file_path is None:
            return

        filename = self._adjacent_visible_file(-1)
        if filename and self._guard_image_navigation(filename):
            self._request_indexed_image(filename)

    def open_next_image(self, _value=False):
        if self.img_count <= 0:
            return

        filename = self._adjacent_visible_file(1)

        if filename and self._guard_image_navigation(filename):
            self._request_indexed_image(filename)

    def _guard_image_navigation(self, target):
        """Resolve only the current image before a user-requested switch."""
        target = os.path.abspath(os.fspath(target))
        if not self.file_path or target == os.path.abspath(self.file_path):
            return True
        self._cancel_annotation_edit_for_navigation()
        self._flush_queued_autosave_for_navigation()
        view = self.annotation_editing.view
        if view is None or not view.dirty:
            return True
        answer = localized_warning(
            self,
            tr('unsaved.navigationTitle'),
            tr(
                'unsaved.navigationPrompt',
                image=os.path.basename(self.file_path),
            ),
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer == QMessageBox.Cancel:
            return False
        if answer == QMessageBox.Save:
            self.save_file()
            current = self.annotation_editing.view
            return current is not None and not current.dirty
        if not self._discard_history_view(view):
            return False
        return True

    def _flush_queued_autosave_for_navigation(self):
        """Complete a safe debounced save before deciding to prompt."""
        view = self.annotation_editing.view
        if (
            view is None
            or not view.dirty
            or not self.auto_saving.isChecked()
            or not self.auto_save_timer.isActive()
            or self.annotation_editing.pending
            or self.annotation_editing.edit_open
            or self.annotation_editing.degraded
            or self.annotation_persistence.has_conflict(view.image_key)
        ):
            return
        self.auto_save_timer.stop()
        self.save_dirty_annotations()

    def open_file(self, _value=False):
        if not self.may_continue():
            return
        path = os.path.dirname(ustr(self.file_path)) if self.file_path else '.'
        formats = ['*.%s' % fmt.data().decode("ascii").lower() for fmt in QImageReader.supportedImageFormats()]
        filters = tr('dialog.imageAnnotationFilter', patterns=' '.join(
            formats
            + [
                '*%s' % annotation_format.extension
                for annotation_format in AnnotationFormat
            ]
        ))
        filename = QFileDialog.getOpenFileName(
            self,
            tr('dialog.chooseImageOrAnnotation', app=__appname__),
            path,
            filters,
        )
        if filename:
            if isinstance(filename, (tuple, list)):
                filename = filename[0]
            previous_index = self.cur_img_idx
            previous_count = self.img_count
            self.cur_img_idx = 0
            self.img_count = 1
            if not self.load_file(filename):
                self.cur_img_idx = previous_index
                self.img_count = previous_count
                self.update_file_navigation_actions()

    def save_file(self, _value=False):
        if (
            self.annotation_editing.pending
            or self.annotation_editing.edit_open
        ):
            self.status(tr('status.finishEdit'))
            return
        if self.file_path:
            self._save_file(self._current_annotation_target())

    def save_file_as(self, _value=False):
        if (
            self.annotation_editing.pending
            or self.annotation_editing.edit_open
        ):
            self.status(tr('status.finishEdit'))
            return
        assert not self.image.isNull(), "cannot save empty image"
        self._save_file(self.save_file_dialog(), explicit=True)

    def save_file_dialog(self, remove_ext=True):
        caption = tr('dialog.chooseFile', app=__appname__)
        filters = tr(
            'dialog.fileFilter', extension=self.annotation_format.extension
        )
        open_dialog_path = self.current_path()
        dlg = QFileDialog(self, caption, open_dialog_path, filters)
        dlg.setDefaultSuffix(self.annotation_format.extension[1:])
        dlg.setAcceptMode(QFileDialog.AcceptSave)
        filename_without_extension = os.path.splitext(self._current_annotation_target())[0]
        dlg.selectFile(filename_without_extension)
        dlg.setOption(QFileDialog.DontUseNativeDialog, False)
        if dlg.exec_():
            full_file_path = ustr(dlg.selectedFiles()[0])
            if remove_ext:
                return os.path.splitext(full_file_path)[0]  # Return file path without the extension.
            else:
                return full_file_path
        return ''

    def _save_file(self, annotation_file_path, *, explicit=False):
        was_degraded = self.annotation_editing.degraded
        if was_degraded and annotation_file_path:
            rescue_path = annotation_file_path
            if not rescue_path.lower().endswith(
                self.annotation_format.extension
            ):
                rescue_path += self.annotation_format.extension
            if os.path.lexists(rescue_path):
                self.error_message(
                    tr('save.rescueTitle'),
                    '<p>%s</p>' % tr('save.rescuePrompt'),
                )
                return
        saved = None
        if annotation_file_path:
            saved = (
                self.save_labels(annotation_file_path, explicit=True)
                if explicit else self.save_labels(annotation_file_path)
            )
        if saved:
            self.refresh_candidate_labels()
            if was_degraded:
                self.annotation_editing.clear_degraded(self.file_path)
                self._rebase_current_history(saved.annotation_path)
            self.update_file_list_item_status(self.file_path)
            self._watch_current_annotation_document()
            if saved.removed:
                self.status(
                    tr('status.removedEmpty', path=saved.annotation_path)
                )
                self.statusBar().show()
            elif saved.document is not None:
                self.status(
                    tr('status.saved', path=saved.annotation_path)
                )
                self.statusBar().show()

    def close_file(self, _value=False):
        if not self.may_continue(target=None):
            return
        self.workbench_session.commit_transition(
            self._workbench_transition_ticket
        )
        if not self._is_image_directory_workspace_member(self.file_path):
            self._begin_workspace_editing_session()
        self.reset_state(preserve_session=True)
        self.set_clean()
        self.toggle_actions(False)
        self.canvas.setEnabled(False)
        self.actions.saveAs.setEnabled(False)

    def delete_image(self):
        if self.file_path is not None:
            self.delete_file_paths([self.file_path])

    def reset_all(self):
        if localized_question(
            self, tr('resetAll'), tr('preferences.resetConfirm'),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self._reset_settings_on_close = True
        if not self.close():
            self._reset_settings_on_close = False
            return
        QProcess.startDetached(
            sys.executable,
            ['-m', 'labelimg'] + sys.argv[1:],
        )

    def may_continue(self, target=None):
        plan = self.workbench_session.plan_transition(
            target,
            self._transition_facts(),
        )
        requirements = set(plan.requirements)
        if (
            TransitionRequirement.RESOLVE_CROP in requirements
            and not self._resolve_crop_before_leave()
        ):
            return False
        if (
            TransitionRequirement.FINISH_ANNOTATION_EDIT in requirements
        ):
            self._cancel_annotation_edit_for_navigation()
        if (
            TransitionRequirement.RESOLVE_EXTERNAL_CONFLICTS in requirements
            and not self._resolve_conflicts_for_close()
        ):
            return False
        dirty_views = list(self.annotation_editing.dirty_views())
        if not dirty_views:
            return self._authorize_workbench_transition(target)

        dialog = QDialog(self)
        dialog.setWindowTitle(tr('unsaved.title'))
        layout = QVBoxLayout(dialog)
        count = QLabel(tr('ui.unsaved.count', count=len(dirty_views)))
        count.setToolTip(tr('unsaved.prompt'))
        layout.addWidget(count)
        table = QTableWidget(len(dirty_views), 2, dialog)
        table.setHorizontalHeaderLabels((
            tr('unsaved.image'),
            tr('unsaved.action'),
        ))
        choices = []
        for row, view in enumerate(dirty_views):
            item = QTableWidgetItem(view.image_key)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            table.setItem(row, 0, item)
            combo = QComboBox(table)
            combo.addItems((
                tr('common.choose'),
                tr('unsaved.save'),
                tr('unsaved.discard'),
            ))
            table.setCellWidget(row, 1, combo)
            choices.append(combo)
        table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(table)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel,
            dialog,
        )
        localize_dialog_buttons(buttons)
        ok_button = buttons.button(QDialogButtonBox.Ok)
        ok_button.setEnabled(False)

        def update_ok():
            ok_button.setEnabled(
                all(combo.currentIndex() > 0 for combo in choices)
            )

        for combo in choices:
            combo.currentIndexChanged.connect(update_ok)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(760, 320)
        present_dialog(dialog, primary=ok_button, scroll=True, icon="status-dirty")
        present_table(table, path_columns=(0,), stretch_path=True)
        if dialog.exec_() != QDialog.Accepted:
            return False

        save_views = [
            view
            for view, combo in zip(dirty_views, choices)
            if combo.currentIndex() == 1
        ]
        if self._save_history_views(save_views) is None:
            return False
        for view, combo in zip(dirty_views, choices):
            if combo.currentIndex() == 2:
                if not self._discard_history_view(view):
                    return False
        self._sync_annotation_history_ui()
        return self._authorize_workbench_transition(target)

    def _transition_facts(self):
        return TransitionFacts(
            crop_active=bool(self._crop_active),
            annotation_edit_open=bool(
                self.annotation_editing.pending
                or self.annotation_editing.edit_open
            ),
            external_conflicts=tuple(
                self.annotation_persistence.conflicts
            ),
            dirty_images=tuple(
                view.image_key
                for view in self.annotation_editing.dirty_views()
            ),
        )

    def _authorize_workbench_transition(self, target):
        facts = self._transition_facts()
        plan = self.workbench_session.plan_transition(target, facts)
        if not plan.ready:
            return False
        self._workbench_transition_ticket = (
            self.workbench_session.authorize_transition(plan, facts)
        )
        return True

    def _resolve_history_targets(self, views):
        targets = {}
        for view in views:
            target = view.current_target or self.annotation_workspace.entry(view.image_key).path_for(
                self.annotation_format
            )
            if self.annotation_workspace.needs_target_selection(view.image_key, target):
                if view.image_key == self.file_path:
                    selected = self.save_file_dialog()
                else:
                    selected, _filter = QFileDialog.getSaveFileName(
                        self, tr('dialog.chooseFile', app=__appname__), target,
                        tr('dialog.fileFilter', extension=os.path.splitext(target)[1]),
                    )
                if not selected:
                    return None
                extension = os.path.splitext(target)[1]
                if not selected.lower().endswith(extension.lower()):
                    selected += extension
                targets[view.image_key] = selected
        for image_key, target in targets.items():
            self.annotation_editing.set_target(image_key, target)
            self.annotation_workspace.confirm_save_target(image_key, target, AnnotationFormat.from_path(target))
        return True

    def _save_history_views(self, views):
        views = tuple(views)
        if not self._resolve_history_targets(views):
            return None
        with self._suspend_annotation_watches():
            outcome = self.annotation_persistence.save_many(
                (view.image_key for view in views),
                self.annotation_format,
            )
        self._sync_annotation_target_ui()
        interrupted_index = bool(outcome.saved) and self.invalidate_directory_load_for_file_operation()
        for receipt in outcome.saved:
            saved = receipt.workspace_save
            if receipt.image_key == self.file_path:
                self.annotation_document = saved.document
            self.update_file_list_item_status(receipt.image_key)
        if interrupted_index:
            self.refresh_file_list_statuses()
        if not outcome.ok:
            self.error_message(
                tr('conflict.saveFailed'),
                '<p>%s</p>' % outcome.failure.error,
            )
            return None
        return outcome.saved_by_image

    def _discard_history_view(self, view):
        baseline = view.saved_baseline
        if (
            baseline is not None
            and not self.annotation_persistence.baseline_is_current(
                baseline
            )
        ):
            self.annotation_persistence.register_conflict(
                AnnotationStorageConflict(
                    self.annotation_persistence.baseline_mismatches(
                        baseline
                    )
                ),
                view.image_key,
            )
            self.update_file_list_item_status(view.image_key)
            self.error_message(
                tr('conflict.discardFailed'),
                '<p>%s</p>' % tr('conflict.storedChanged'),
            )
            return False
        self.annotation_editing.remove_images((view.image_key,))
        self.annotation_persistence.release(view)
        self.annotation_scene.forget_image(view.image_key)
        if view.image_key == self.file_path:
            self.dirty = False
        self.update_file_list_item_status(view.image_key)
        return True


    def error_message(self, title, message):
        return localized_critical(self, title,
                                    '<p><b>%s</b></p>%s' % (title, message))

    def current_path(self):
        return os.path.dirname(self.file_path) if self.file_path else '.'
