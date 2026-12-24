"""FileActionsMixin extracted from the top-level workbench window."""

#!/usr/bin/env python
# -*- coding: utf-8 -*-
import os.path
import platform
import subprocess

from functools import partial

from PyQt5.QtCore import (
    QObject,
    QEventLoop,
    QFileInfo,
    QItemSelectionModel,
    QModelIndex,
    QMimeData,
    QSignalBlocker,
    QThread,
    Qt,
    QUrl,
    pyqtSignal,
    pyqtSlot,
)
from PyQt5.QtGui import QImage, QImageReader
from PyQt5.QtWidgets import QAbstractItemView, QAction, QApplication, QDialog, QInputDialog, QLineEdit, QMessageBox, QProgressDialog
from labelimg.ui.menu import Menu as QMenu

import labelimg.ui.generated_resources  # noqa: F401 - registers Qt resources
from labelimg.ui.actions import new_icon
from labelimg.localization.runtime import localize_message_box_buttons, question as localized_question, tr, warning as localized_warning
from labelimg.annotations import AnnotationFormat, annotation_stems_for_image, fingerprint_image
from labelimg.files import discover_images
from labelimg.platform.text import native_text as ustr
from labelimg.files.ui.list_widget import BatchRenameDialog, CURRENT_IMAGE_ROLE, FILE_CATEGORY_LABELS_ROLE, FILE_ANNOTATION_STATE_ROLE, FILE_PERSISTENCE_FLAGS_ROLE, FILE_QUALITY_FINDINGS_ROLE, FILE_REVIEW_STATE_ROLE, validate_base_name, validate_rename_mapping
from labelimg.files.application.operations import FileOperationError
from labelimg.files.application.transaction import FileOperationBlocked
from labelimg.files.ui.progressive_controller import ProgressiveImageActions


class _ImageDecodeWorker(QObject):
    finished = pyqtSignal(int, str, object)

    def __init__(self, generation, path):
        super().__init__()
        self.generation = generation
        self.path = path

    @pyqtSlot()
    def run(self):
        try:
            reader = QImageReader(self.path)
            reader.setAutoTransform(True)
            image = reader.read()
        except Exception:
            image = QImage()
        self.finished.emit(
            self.generation,
            self.path,
            image,
        )


class FileActionsMixin(ProgressiveImageActions):
    def cleanup_annotation_files(self, _checked=False):
        from labelimg.files.ui.cleanup_dialog import show_annotation_cleanup

        show_annotation_cleanup(self)

    def sync_workspace_tool_actions(self):
        image_dir = getattr(self, 'dir_name', None)
        annotation_dir = self.default_save_dir or image_dir
        self.actions.cleanupAnnotations.setEnabled(bool(
            image_dir and annotation_dir and os.path.isdir(image_dir)
            and os.path.isdir(annotation_dir)
        ))
        self.actions.annotationStatistics.setEnabled(bool(
            image_dir or getattr(self, 'file_path', None)
        ))

    def _ensure_image_decode_cache(self):
        cache = getattr(self, "_image_decode_cache", None)
        if cache is None:
            from labelimg.files.ui.progressive_images import NavigationImageCache

            cache = NavigationImageCache(fingerprint_for=fingerprint_image,
                                         preview_size=self._navigation_preview_size())
            self._image_decode_cache = cache
            self.destroyed.connect(cache.shutdown)
        return cache

    def _prefetch_adjacent_images(self):
        if not self.file_path:
            return
        projection = getattr(self, '_file_list_projection', None)
        if projection is None:
            return
        direction = getattr(self, '_navigation_direction', 1)
        candidates = []
        for step, count in ((direction, 4), (-direction, 2)):
            path = self.file_path
            for _ in range(count):
                path = projection.adjacent_visible(path, step)
                if not path:
                    break
                candidates.append(path)
        cache = self._ensure_image_decode_cache()
        cache.preview_size = self._navigation_preview_size()
        cache.prefetch(candidates, current_path=self.file_path)

    def shutdown_image_decode_cache(self):
        self._cancel_image_refinement()
        refinement = getattr(self, '_refinement_loader', None)
        if refinement is not None:
            refinement.shutdown()
        self.cancel_image_navigation()
        loader = getattr(self, '_navigation_loader', None)
        if loader is not None:
            loader.shutdown()
        cache = getattr(self, "_image_decode_cache", None)
        if cache is not None:
            cache.shutdown()

    def cancel_image_navigation(self):
        self._navigation_generation = getattr(self, '_navigation_generation', 0) + 1
        self._navigation_load_path = None
        loader = getattr(self, '_navigation_loader', None)
        if loader is not None:
            loader.cancel()

    def _requires_async_image_load(self, path):
        size = QImageReader(path).size()
        return size.width() * size.height() > 4_000_000

    def _request_indexed_image(self, path):
        """Use warm/small images immediately, decode cold large images off-thread."""
        self._note_navigation_activity(path)
        if path == getattr(self, '_navigation_load_path', None):
            return True  # Key repeat must not invalidate a decode in progress.
        if path == self.file_path and getattr(self, '_navigation_load_path', None):
            self.cancel_image_navigation()
            self.update_file_navigation_actions()
            return True
        cache = self._ensure_image_decode_cache()
        cached = cache.get(path)
        if not getattr(self, '_navigation_load_path', None) and (
            cached is not None or not self._requires_async_image_load(path)
        ):
            return self._load_indexed_image(path)
        from labelimg.files.ui.navigation_loader import NavigationLoader

        loader = getattr(self, '_navigation_loader', None)
        if loader is None:
            loader = NavigationLoader(cache, self)
            loader.completed.connect(self._navigation_image_ready)
            self._navigation_loader = loader
        self._navigation_generation = getattr(self, '_navigation_generation', 0) + 1
        self._navigation_load_path = path
        loader.submit(self._navigation_generation, path)
        self.status(tr('status.loading', name=os.path.basename(path)))
        self.update_file_navigation_actions()
        return True

    def _navigation_image_ready(self, generation, path, image, token):
        if generation != self._navigation_generation or path != self._navigation_load_path:
            return
        self._navigation_load_path = None
        if path not in self.m_img_list:
            self.update_file_navigation_actions()
            return
        from labelimg.files.ui.image_decode_cache import _source_token

        if token != _source_token(path):
            self._request_indexed_image(path)
            return
        # Annotation edits or a source change during decode must not be lost.
        if self._guard_image_navigation(path):
            self._load_indexed_image(path, prepared_image=image)
        self.update_file_navigation_actions()

    def update_file_menu(self):
        curr_file_path = self.file_path

        def exists(filename):
            return os.path.exists(filename)
        menu = self.menus.recentFiles
        menu.clear()
        files = [f for f in self.recent_files if f !=
                 curr_file_path and exists(f)]
        for i, f in enumerate(files):
            icon = new_icon('recent-file')
            action = QAction(
                icon, '&%d %s' % (i + 1, QFileInfo(f).fileName()), self)
            action.triggered.connect(partial(self.load_recent, f))
            menu.addAction(action)


    def selected_file_paths(self):
        selected = {
            item.data(Qt.UserRole)
            for item in self.file_list_widget.selectedItems()
        }
        return [
            image_path
            for image_path in self.m_img_list
            if image_path in selected
        ]


    def visible_file_paths(self):
        visible = {
            item.data(Qt.UserRole)
            for item in self.file_list_widget.visible_items()
        }
        return [
            image_path
            for image_path in self.m_img_list
            if image_path in visible
        ]


    def focus_image_search(self):
        self.file_list_controls.focus_search()


    def open_first_image_search_result(self):
        if not self.file_list_controls.state.search_active:
            return
        visible = self.visible_file_paths()
        if not visible:
            return
        target = visible[0]
        self.open_file_list_path(target)
        if self.file_path == target:
            self.canvas.setFocus(Qt.ShortcutFocusReason)


    def apply_file_list_view(self, scroll_current=True, *, resort=False):
        if not hasattr(self, 'file_list_controls'):
            return
        state = self.file_list_controls.state
        items = {
            self.file_list_widget.item(row).data(Qt.UserRole):
            self.file_list_widget.item(row)
            for row in range(self.file_list_widget.count())
        }
        # Published rows may still be a prefix of the discovered workspace.
        # View refreshes must never turn that prefix into the workspace itself.
        paths = list(self.m_img_list)
        annotation_states = {
            path: item.data(FILE_ANNOTATION_STATE_ROLE)
            for path, item in items.items()
        }
        review_states = {
            path: item.data(FILE_REVIEW_STATE_ROLE)
            for path, item in items.items()
        }
        persistence_flags = {
            path: tuple(
                item.data(FILE_PERSISTENCE_FLAGS_ROLE) or ()
            )
            for path, item in items.items()
        }
        quality_findings = {
            path: tuple(item.data(FILE_QUALITY_FINDINGS_ROLE) or ())
            for path, item in items.items()
        }
        category_labels = {
            path: item.data(FILE_CATEGORY_LABELS_ROLE) or ()
            for path, item in items.items()
        }
        previous_projection = getattr(self, '_file_list_projection', None)
        include_advanced_filters = self.file_list_controls.index_complete
        same_sort = (
            previous_projection is not None
            and previous_projection.query.sort_key == state.sort_key
            and previous_projection.query.descending == state.descending
        )
        # Discovery already supplies ascending names. Keep the annotation
        # sequence while editing so Next still follows the original neighbor.
        presorted = (
            state.sort_key == 'name' and not state.descending
            and (previous_projection is None or same_sort)
        ) or (state.sort_key == 'annotation' and same_sort and not resort)
        projection = state.project(
            paths,
            self.dir_name,
            annotation_state_for=annotation_states.get,
            review_state_for=review_states.get,
            persistence_flags_for=persistence_flags.get,
            quality_findings_for=quality_findings.get,
            presorted=presorted,
            include_advanced_filters=include_advanced_filters,
            labels_for=category_labels.get,
        )
        ordered = projection.ordered_paths
        self._file_list_projection = projection
        visible_paths = set(projection.visible_paths)
        selected_paths = {
            item.data(Qt.UserRole)
            for item in self.file_list_widget.selectedItems()
        }
        focused_item = self.file_list_widget.currentItem()
        focused_path = (
            focused_item.data(Qt.UserRole)
            if focused_item is not None
            else None
        )
        blocker = QSignalBlocker(self.file_list_widget)
        row_paths = tuple(path for path in ordered if path in items)
        if row_paths != tuple(items):
            self.file_list_widget.setItems(items[path] for path in row_paths)
        self.m_img_list = list(ordered)
        self._file_row_by_path = {
            path: index for index, path in enumerate(row_paths)
        }
        self.img_count = len(self.m_img_list)
        self.file_list_widget.set_visible_items(
            items[path] for path in row_paths if path in visible_paths
        )
        self.file_list_widget.set_selected_items(
            items[path] for path in row_paths if path in selected_paths
        )
        visible_count = 0
        current_item = None
        focused_item = None
        for row, path in enumerate(row_paths):
            item = self.file_list_widget.item(row)
            matches = path in visible_paths
            if matches:
                visible_count += 1
            if path == self.file_path:
                current_item = item
            if path == focused_path and matches:
                focused_item = item
        if focused_item is not None:
            self.file_list_widget.selectionModel().setCurrentIndex(
                self.file_list_widget.indexFromItem(focused_item),
                QItemSelectionModel.NoUpdate,
            )
        else:
            self.file_list_widget.selectionModel().setCurrentIndex(
                QModelIndex(),
                QItemSelectionModel.NoUpdate,
            )
        self.file_list_widget._range_anchor_row = None
        del blocker
        if self.file_path in self.m_img_list:
            self.cur_img_idx = self.m_img_list.index(self.file_path)
        self.file_list_controls.set_workspace_available(
            bool(self.dir_name and self.img_count)
        )
        show_empty = bool(
            state.filter_active
            and self.img_count
            and visible_count == 0
        )
        self.file_list_stack.setCurrentWidget(
            self.file_list_empty_state
            if show_empty
            else self.file_list_widget
        )
        self.update_current_file_marker()
        if (
            scroll_current
            and current_item is not None
            and not current_item.isHidden()
        ):
            self.file_list_widget.scrollToItem(
                current_item,
                QAbstractItemView.EnsureVisible,
            )


    def update_file_navigation_actions(self):
        if not hasattr(self, 'actions'):
            return
        self.actions.openPrev.setEnabled(
            self._adjacent_visible_file(-1) is not None
        )
        self.actions.openNext.setEnabled(
            self._adjacent_visible_file(1) is not None
        )
        if hasattr(self, 'top_commands'):
            total = len(self.m_img_list)
            current_row = (
                self.m_img_list.index(self.file_path)
                if self.file_path in self.m_img_list else None
            )
            if current_row is not None:
                self.cur_img_idx = current_row
            current = (
                current_row + 1
                if current_row is not None
                else (1 if self.file_path else 0)
            )
            self.top_commands.set_counter(current, total or current)
        self.update_image_title()


    def _adjacent_visible_file(self, direction):
        # Deletion owns a specific replacement until its pixels are ready.
        # Navigating from a temporary empty session would restart at row one.
        if getattr(self, '_deferred_image_load_path', None):
            return None
        projection = getattr(self, '_file_list_projection', None)
        if projection is None:
            return None
        pending = getattr(self, '_navigation_load_path', None)
        if pending and pending == projection.adjacent_visible(self.file_path, -direction):
            # Reversing before the next frame is ready cancels that step,
            # including at the first/last visible image.
            return self.file_path
        # Navigate from the displayed frame. Repeat events during a decode are
        # coalesced into this one step instead of accumulating invisible steps.
        path = projection.adjacent_visible(self.file_path, direction)
        # External moves/renames can leave stale rows until a directory refresh.
        # Do not keep retrying a missing neighbor and trap the user between the
        # remaining adjacent images. Keep rows/history intact for explicit refresh.
        while path is not None and not os.path.isfile(path):
            path = projection.adjacent_visible(path, direction)
        return path


    def update_file_selection_count(self):
        if not hasattr(self, 'file_selection_count_label'):
            return
        selected_count = len(self.file_list_widget.selectedItems())
        total_count = self.file_list_widget.count()
        filter_active = bool(
            hasattr(self, 'file_list_controls')
            and self.file_list_controls.state.filter_active
        )
        if not filter_active:
            detail = (
                tr('fileCount.selected', selected=selected_count, total=total_count)
                if selected_count
                else tr('fileCount.total', total=total_count)
            )
            from labelimg.workbench.file_panel import update_file_panel_selection
            update_file_panel_selection(self, detail)
            return
        visible_count = len(self.file_list_widget.visible_items())
        hidden_selected = sum(
            item.isHidden()
            for item in self.file_list_widget.selectedItems()
        )
        parts = [tr('fileCount.visible', visible=visible_count, total=total_count)]
        if selected_count:
            selection = tr('fileCount.selectedShort', selected=selected_count)
            if hidden_selected:
                selection += tr('fileCount.hidden', hidden=hidden_selected)
            parts.append(selection)
        if (
            filter_active
            and self.file_path
            and self.file_path in self.m_img_list
            and self.file_path not in self.visible_file_paths()
        ):
            parts.append(tr('fileCount.currentHidden'))
        from labelimg.workbench.file_panel import update_file_panel_selection
        update_file_panel_selection(self, ' · '.join(parts))


    def update_current_file_marker(self):
        current_path = (
            os.path.abspath(self.file_path)
            if self.file_path
            else None
        )
        previous_path = getattr(self, '_marked_file_path', None)
        for path, value in ((previous_path, False), (current_path, True)):
            row = getattr(self, '_file_row_by_path', {}).get(path)
            if row is not None:
                item = self.file_list_widget.item(row)
                if item is not None:
                    item.setData(CURRENT_IMAGE_ROLE, value)
        self._marked_file_path = current_path
        self.file_list_widget.viewport().update()
        self.update_file_selection_count()
        self.update_file_navigation_actions()


    def open_selected_file(self):
        paths = self.selected_file_paths()
        if len(paths) != 1:
            return
        self.open_file_list_path(paths[0])


    def open_file_list_path(self, filename):
        filename = ustr(filename)
        if filename not in self.m_img_list:
            return
        if not self._guard_image_navigation(filename):
            return
        self._request_indexed_image(filename)


    def pop_file_list_menu(self, point):
        item = self.file_list_widget.itemAt(point)
        menu = QMenu(self.file_list_widget)
        if item is None:
            select_all = menu.addAction(tr('fileMenu.selectAll'))
            select_all.triggered.connect(
                self.file_list_widget.select_all_visible
            )
            select_all.setEnabled(self.file_list_widget.count() > 0)
            menu.exec_(
                self.file_list_widget.viewport().mapToGlobal(point)
            )
            return

        self.populate_file_selection_menu(menu)
        menu.exec_(self.file_list_widget.viewport().mapToGlobal(point))


    def populate_file_selection_menu(self, menu):
        """Build fresh actions for both the right-click and footer menus."""
        menu.clear()
        paths = self.selected_file_paths()
        count = len(paths)

        open_action = menu.addAction(tr('fileMenu.open'))
        open_action.setEnabled(count == 1)
        open_action.triggered.connect(self.open_selected_file)

        rename_text = tr('fileMenu.rename') if count == 1 else tr('fileMenu.batchRename')
        rename_action = menu.addAction(rename_text)
        rename_action.setEnabled(count > 0)
        rename_action.triggered.connect(self.rename_selected_files)

        reveal = menu.addAction(tr('fileMenu.reveal'))
        reveal.setEnabled(count == 1)
        reveal.triggered.connect(self.reveal_selected_file)

        menu.addSeparator()
        review_menu = menu.addMenu(tr('fileMenu.setReview'))
        review_enabled = (
            count > 0
            and self.annotation_format
            is AnnotationFormat.PASCAL_VOC
        )
        for title, state in (
            (tr('fileMenu.markVerified'), 'verified'),
            (tr('fileMenu.markQuestioned'), 'questioned'),
            (tr('fileMenu.clearReview'), 'unreviewed'),
        ):
            review_action = review_menu.addAction(title)
            review_action.setEnabled(review_enabled)
            review_action.triggered.connect(
                partial(self.set_selected_review_state, state)
            )

        select_menu = menu.addMenu(tr('fileMenu.select'))
        select_all = select_menu.addAction(tr('fileMenu.selectAll'))
        select_all.triggered.connect(
            self.file_list_widget.select_all_visible
        )
        invert = select_menu.addAction(tr('fileMenu.invert'))
        invert.triggered.connect(self.invert_file_selection)
        state_menu = select_menu.addMenu(tr('fileMenu.byAnnotation'))
        for title, state in (
            (tr('state.unannotated'), 'unannotated'),
            (tr('state.annotated'), 'annotated'),
        ):
            action = state_menu.addAction(title)
            action.triggered.connect(
                partial(self.select_files_by_annotation_state, state)
            )
        review_state_menu = select_menu.addMenu(tr('fileMenu.byReview'))
        for title, state in (
            (tr('state.unreviewed'), 'unreviewed'),
            (tr('state.questioned'), 'questioned'),
            (tr('state.verified'), 'verified'),
        ):
            action = review_state_menu.addAction(title)
            action.triggered.connect(
                partial(self.select_files_by_review_state, state)
            )
        clear_selection = select_menu.addAction(tr('fileMenu.clearSelection'))
        clear_selection.triggered.connect(
            self.file_list_widget.clearSelection
        )

        copy_menu = menu.addMenu(tr('fileMenu.copy'))
        copy_images = copy_menu.addAction(tr('fileMenu.imageFiles'))
        copy_images.triggered.connect(self.copy_selected_image_files)
        copy_labels = copy_menu.addAction(tr('fileMenu.labelFiles'))
        copy_labels.triggered.connect(self.copy_selected_label_files)
        copy_images_and_labels = copy_menu.addAction(
            tr('fileMenu.imageAndLabelFiles')
        )
        copy_images_and_labels.triggered.connect(
            self.copy_selected_image_and_label_files
        )
        copy_menu.addSeparator()
        for title, representation in (
            (tr('fileMenu.fileName'), 'name'),
            (tr('fileMenu.relativePath'), 'relative'),
            (tr('fileMenu.fullPath'), 'absolute'),
        ):
            action = copy_menu.addAction(title)
            action.triggered.connect(
                partial(
                    self.copy_selected_file_paths,
                    representation,
                )
            )

        menu.addSeparator()
        annotation_count = self.file_operations.annotation_count(paths)
        clear_annotations = menu.addAction(
            tr('fileMenu.clearAnnotations', count=count)
        )
        clear_annotations.setEnabled(
            annotation_count > 0
            or (
                self.file_path in paths
                and bool(self.dirty or self.canvas.shapes)
            )
        )
        clear_annotations.triggered.connect(
            self.clear_selected_file_annotations
        )

        delete_files = menu.addAction(
            tr('fileMenu.deleteFiles', count=count)
        )
        delete_files.setEnabled(count > 0)
        delete_files.triggered.connect(self.delete_selected_files)


    def invert_file_selection(self):
        blocker = QSignalBlocker(self.file_list_widget)
        self.file_list_widget.invert_visible_selection()
        del blocker
        self.update_file_selection_count()
        self.file_list_widget.viewport().update()


    def _select_files_by_role(self, role, state):
        blocker = QSignalBlocker(self.file_list_widget)
        self.file_list_widget.set_selected_items(
            item for item in self.file_list_widget.visible_items()
            if item.data(role) == state
        )
        del blocker
        self.update_file_selection_count()
        self.file_list_widget.viewport().update()


    def select_files_by_annotation_state(
        self, state, _checked=False
    ):
        self._select_files_by_role(FILE_ANNOTATION_STATE_ROLE, state)


    def select_files_by_review_state(self, state, _checked=False):
        self._select_files_by_role(FILE_REVIEW_STATE_ROLE, state)


    def copy_selected_file_paths(self, representation, _checked=False):
        values = []
        for path in self.selected_file_paths():
            if representation == 'name':
                value = os.path.basename(path)
            elif representation == 'relative':
                value = self.file_list_display_path(path)
            else:
                value = os.path.abspath(path)
            values.append(value)
        self._system_clipboard().setText('\n'.join(values))


    def _system_clipboard(self):
        return QApplication.clipboard()


    def copy_selected_image_files(self, _checked=False):
        return self._copy_selected_files_to_clipboard(
            include_images=True,
            include_annotations=False,
        )


    def copy_selected_label_files(self, _checked=False):
        return self._copy_selected_files_to_clipboard(
            include_images=False,
            include_annotations=True,
        )


    def copy_selected_image_and_label_files(self, _checked=False):
        return self._copy_selected_files_to_clipboard(
            include_images=True,
            include_annotations=True,
        )


    def _copy_selected_files_to_clipboard(
        self,
        *,
        include_images,
        include_annotations,
    ):
        image_paths = self.selected_file_paths()
        if not image_paths:
            return False
        unavailable = self._unavailable_clipboard_images(image_paths)
        if unavailable:
            localized_warning(
                self,
                tr('fileClipboard.unavailableTitle'),
                tr(
                    'fileClipboard.unavailableImages',
                    paths='\n'.join(unavailable),
                ),
            )
            return False

        resources = ()
        images_without_resources = ()
        if include_annotations:
            if (
                self.annotation_persistence.conflicts
                and not self._resolve_conflicts_for_close()
            ):
                return False
            if self._selected_current_image_is_dirty(image_paths):
                answer = self._prompt_unsaved_file_clipboard_transfer()
                if answer == QMessageBox.Cancel:
                    return False
                if answer == QMessageBox.Save:
                    if not self.save_current_annotations_directly():
                        return False
                    if self.dirty:
                        return False
            try:
                selection = self.file_operations.associated_annotation_resources(image_paths)
            except FileOperationError as error:
                self.show_file_operation_failures(tr('status.noLabelFilesToCopy'), [(image_paths[0], error)])
                return False
            resources = selection.resources
            images_without_resources = selection.images_without_resources

        if include_annotations and not resources and not include_images:
            self.status(tr('status.noLabelFilesToCopy'))
            return False

        mime_data = QMimeData()
        mime_data.setUrls([
            QUrl.fromLocalFile(os.path.abspath(path))
            for path in (
                *(image_paths if include_images else ()),
                *resources,
            )
        ])
        self._system_clipboard().setMimeData(mime_data)
        if not include_annotations:
            self.status(tr(
                'status.copiedImageFiles',
                count=len(image_paths),
            ))
        elif not include_images and images_without_resources:
            self.status(tr(
                'status.copiedLabelFilesMissing',
                labels=len(resources),
                missing=len(images_without_resources),
            ))
        elif not include_images:
            self.status(tr(
                'status.copiedLabelFiles',
                count=len(resources),
            ))
        elif images_without_resources:
            self.status(tr(
                'status.copiedImageAndLabelFilesMissing',
                images=len(image_paths),
                labels=len(resources),
                missing=len(images_without_resources),
            ))
        else:
            self.status(tr(
                'status.copiedImageAndLabelFiles',
                images=len(image_paths),
                labels=len(resources),
            ))
        return True


    def _selected_current_image_is_dirty(self, image_paths):
        if not self.file_path or not self.dirty:
            return False
        current_key = os.path.normcase(os.path.abspath(self.file_path))
        return any(
            os.path.normcase(os.path.abspath(path)) == current_key
            for path in image_paths
        )


    @staticmethod
    def _unavailable_clipboard_images(image_paths):
        unavailable = []
        for path in image_paths:
            try:
                if not os.path.isfile(path):
                    raise FileNotFoundError(path)
                with open(path, 'rb'):
                    pass
            except OSError:
                unavailable.append(os.path.abspath(path))
        return tuple(unavailable)


    def _prompt_unsaved_file_clipboard_transfer(self):
        box = QMessageBox(
            QMessageBox.Warning,
            tr('fileClipboard.unsavedTitle'),
            tr(
                'fileClipboard.unsavedPrompt',
                image=os.path.basename(self.file_path),
            ),
            QMessageBox.NoButton,
            self,
        )
        box.setStandardButtons(
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel
        )
        box.setDefaultButton(QMessageBox.Cancel)
        localize_message_box_buttons(box)
        box.button(QMessageBox.Save).setText(
            tr('fileClipboard.saveAndCopy')
        )
        box.button(QMessageBox.Discard).setText(
            tr('fileClipboard.copySaved')
        )
        box.exec_()
        answer = box.standardButton(box.clickedButton())
        return (
            answer
            if answer in (QMessageBox.Save, QMessageBox.Discard)
            else QMessageBox.Cancel
        )


    def reveal_selected_file(self):
        paths = self.selected_file_paths()
        if len(paths) != 1:
            return
        path = os.path.abspath(paths[0])
        try:
            if platform.system() == 'Windows':
                subprocess.Popen(
                    ['explorer.exe', '/select,%s' % path]
                )
            elif platform.system() == 'Darwin':
                subprocess.Popen(['open', '-R', path])
            else:
                subprocess.Popen(
                    ['xdg-open', os.path.dirname(path)]
                )
        except OSError as error:
            self.error_message(
                tr('error.fileManager'),
                u'<p>%s</p>' % error,
            )


    def clear_selected_file_annotations(self):
        paths = self.selected_file_paths()
        if not paths:
            return
        count = self.file_operations.annotation_count(paths)
        answer = localized_question(
            self,
            tr('fileOps.clearTitle'),
            tr('fileOps.clearConfirm', files=len(paths), annotations=count),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        current_path = self.file_path
        outcome = self.run_file_operation(
            paths,
            tr('fileOps.clearing'),
            partial(self.file_operations.execute, 'clear'),
        )
        result = outcome.file_result
        self.display_adjustment_controller.remove_images(
            result.succeeded_images
        )
        self._warn_manual_trash_recovery(result)
        self.rescan_annotation_workspace()
        self.refresh_file_list_statuses()
        processed = set(
            result.succeeded_images + result.failed_images
        )
        if current_path in processed and os.path.isfile(current_path):
            self.load_file(current_path)
        self.report_file_operation_result(
            tr('fileOps.clear'),
            result,
        )


    def delete_selected_files(self):
        paths = self.selected_file_paths()
        if not paths:
            return
        answer = localized_question(
            self,
            tr('fileOps.deleteTitle'),
            tr('fileOps.deleteConfirm', count=len(paths)),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self.delete_file_paths(paths)


    def delete_file_paths(self, paths):
        before = list(self.m_img_list)
        visible_before = set(self.visible_file_paths())
        old_current = self.file_path
        old_index = (
            before.index(old_current)
            if old_current in before
            else 0
        )
        outcome = self.run_file_operation(
            paths,
            tr('fileOps.deleting'),
            partial(self.file_operations.execute, 'delete'),
        )
        result = outcome.file_result
        self._warn_manual_trash_recovery(result)
        # Re-index annotations only when this operation touched them. Plain
        # image deletion cannot alter the annotation index.
        if not self.file_list_controls.index_complete or any(
            os.path.splitext(path)[1].casefold() in ('.xml', '.txt', '.json')
            for path in result.affected_paths
        ):
            self.rescan_annotation_workspace()
        self.rebuild_file_list_after_deletion(
            before,
            old_current,
            old_index,
            result,
            visible_before=visible_before,
        )
        self.report_file_operation_result(tr('fileOps.delete'), result)
        return result


    def _warn_manual_trash_recovery(self, result):
        manual_count = sum(
            not resource.identity.actionable
            for resource in result.trashed_resources
        )
        if not manual_count:
            return
        localized_warning(
            self,
            tr('fileOps.manualRecoveryTitle'),
            tr('fileOps.manualRecovery', count=manual_count),
        )


    def run_file_operation(self, paths, title, operation):
        self.invalidate_directory_load_for_file_operation()
        progress = None
        position = [0]
        if len(paths) > 1:
            progress = QProgressDialog(
                title,
                tr('common.cancel'),
                0,
                len(paths),
                self,
            )
            progress.setWindowModality(Qt.WindowModal)
            progress.setMinimumDuration(400)

        def should_continue():
            if progress is not None:
                progress.setValue(position[0])
                QApplication.processEvents()
            else:
                QApplication.processEvents(
                    QEventLoop.ExcludeUserInputEvents
                )
            if progress is not None and progress.wasCanceled():
                return False
            position[0] += 1
            return True

        result = operation(paths, should_continue=should_continue)
        if progress is not None:
            progress.setValue(len(paths))
        return result


    def rebuild_file_list_after_deletion(
        self,
        before,
        old_current,
        old_index,
        result,
        visible_before=None,
    ):
        visible_before = set(before) if visible_before is None else visible_before
        succeeded = set(result.succeeded_images)
        failed = set(result.failed_images)
        existing = {
            self.file_list_widget.item(row).data(Qt.UserRole): self.file_list_widget.item(row)
            for row in range(self.file_list_widget.count())
        }
        self.m_img_list = [path for path in before if path not in succeeded]
        blocker = QSignalBlocker(self.file_list_widget)
        self.file_list_widget.setItems(
            existing[path] if path in existing else self._file_list_item(path)
            for path in self.m_img_list
        )
        self._file_row_by_path = {path: row for row, path in enumerate(self.m_img_list)}
        # Shared CreateML rewrites and partial failures can change surviving
        # annotation statuses; ordinary successful per-image deletes cannot.
        shared_changed = (
            not self.file_list_controls.index_complete
            or any(path.lower().endswith('.json') for path in result.affected_paths)
        )
        changed_stems = {
            os.path.normcase(os.path.splitext(path)[0])
            for path in result.affected_paths
            if os.path.splitext(path)[1].casefold() in ('.xml', '.txt')
        }
        refresh_paths = set(failed)
        if shared_changed:
            refresh_paths.update(self.m_img_list)
        elif changed_stems:
            refresh_paths.update(
                path for path in self.m_img_list
                if any(os.path.normcase(stem) in changed_stems
                       for stem in annotation_stems_for_image(
                           path, self.default_save_dir, self.dir_name))
            )
        for path in refresh_paths:
            self.update_file_list_item_status(path, refresh_view=False)
        self.file_list_controls.set_index_complete(True)
        self.apply_file_list_view(scroll_current=False)
        del blocker
        remaining = set(self.m_img_list)

        next_path = None
        if old_current and old_current not in succeeded:
            if old_current in self.m_img_list:
                next_path = old_current
        elif old_current:
            for candidate in before[old_index + 1:]:
                if candidate in remaining and candidate in visible_before:
                    next_path = candidate
                    break
            if next_path is None:
                for candidate in reversed(before[:old_index]):
                    if candidate in remaining and candidate in visible_before:
                        next_path = candidate
                        break

        if (
            next_path is not None and next_path == old_current
            and old_current not in failed
        ):
            self.cur_img_idx = self.m_img_list.index(old_current)
            self.update_current_file_marker()
        elif next_path is not None:
            self.cur_img_idx = self.m_img_list.index(next_path)
            self.load_file_after_deletion(next_path)
        elif self.visible_file_paths():
            self.load_file_after_deletion(self.visible_file_paths()[0])
        else:
            self.cur_img_idx = 0
            self.reset_state()
            self.set_clean()
            self.toggle_actions(False)
            self.canvas.setEnabled(False)
            self.actions.saveAs.setEnabled(False)
            self.update_current_file_marker()

        self.file_list_widget._restore_selection_paths(failed)
        self.update_file_selection_count()


    def _ensure_deferred_image_loading(self):
        if hasattr(self, '_deferred_image_load_generation'):
            return
        self._deferred_image_load_generation = 0
        self._deferred_image_load_jobs = {}
        self._deferred_image_load_path = None


    def cancel_deferred_image_load(self):
        self._ensure_deferred_image_loading()
        self._deferred_image_load_generation += 1
        self._deferred_image_load_path = None
        if hasattr(self, 'file_list_widget'):
            self.file_list_widget.setEnabled(True)


    def finish_deferred_image_loads(self, timeout_ms=5000):
        """Stop projecting pending decodes and join their worker threads."""
        self.cancel_deferred_image_load()
        for thread, _worker in tuple(
            self._deferred_image_load_jobs.values()
        ):
            thread.quit()
            if thread.isRunning() and not thread.wait(timeout_ms):
                return False
        return True


    def load_file_after_deletion(self, path):
        """Release old pixels and decode the replacement off the UI thread."""
        self._ensure_deferred_image_loading()
        self._deferred_image_load_generation += 1
        generation = self._deferred_image_load_generation

        self.reset_state()
        self._deferred_image_load_path = path
        self.set_clean()
        self.toggle_actions(False)
        self.canvas.setEnabled(False)
        self.actions.saveAs.setEnabled(False)
        self.file_list_widget.setEnabled(False)
        self.update_current_file_marker()
        self.update_file_navigation_actions()
        self.status(tr('status.loading', name=os.path.basename(path)))

        thread = QThread(self)
        worker = _ImageDecodeWorker(generation, path)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(
            thread.quit,
            Qt.DirectConnection,
        )
        worker.finished.connect(self._deferred_image_decoded)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(
            partial(self._deferred_image_thread_finished, generation)
        )
        thread.finished.connect(thread.deleteLater)
        self._deferred_image_load_jobs[generation] = (thread, worker)
        thread.start()


    def _deferred_image_decoded(self, generation, path, image):
        job = self._deferred_image_load_jobs.get(generation)
        if job is not None:
            job[0].wait()
        if generation != self._deferred_image_load_generation:
            return
        self._deferred_image_load_path = None
        try:
            self.load_file(path, prepared_image_data=image)
        finally:
            self.file_list_widget.setEnabled(True)


    def _deferred_image_thread_finished(self, generation):
        self._deferred_image_load_jobs.pop(generation, None)


    def rescan_annotation_workspace(self):
        directory = self.default_save_dir or self.dir_name
        if directory and os.path.isdir(directory):
            self.annotation_workspace.scan(directory)
        self.refresh_candidate_labels()


    def report_file_operation_result(self, title, result):
        if result.failures:
            self.show_file_operation_failures(
                tr('fileOps.partialFailure', title=title),
                [
                    (
                        failure.path,
                        failure.reason,
                    )
                    for failure in result.failures
                ],
            )
            return
        message = tr(
            'fileOps.complete',
            title=title,
            count=len(result.succeeded_images),
        )
        if result.canceled:
            message += tr('fileOps.canceled')
        self.status(message)


    def show_file_operation_failures(self, title, failures):
        details = '\n'.join(
            '%s: %s' % (path, error)
            for path, error in failures
        )
        localized_warning(
            self,
            title,
            '%s\n\n%s' % (title, details),
        )


    def rename_selected_files(self):
        paths = self.selected_file_paths()
        if not paths:
            return
        if len(paths) == 1:
            self.rename_single_file(paths[0])
            return
        dialog = BatchRenameDialog(
            paths,
            self.dir_name,
            save_dir=self.default_save_dir,
            parent=self,
        )
        if dialog.exec_() != QDialog.Accepted:
            return
        self.execute_file_rename(dialog.mapping)


    def rename_single_file(self, source):
        stem, extension = os.path.splitext(os.path.basename(source))
        new_stem, accepted = QInputDialog.getText(
            self,
            tr('rename.title'),
            tr('rename.prompt', extension=extension),
            QLineEdit.Normal,
            stem,
        )
        if not accepted:
            return
        new_stem = new_stem.strip()
        target = os.path.join(
            os.path.dirname(source),
            new_stem + extension,
        )
        error = validate_base_name(new_stem, target)
        if not error:
            error = validate_rename_mapping(
                {source: target},
                self.default_save_dir,
            ).get(source, '')
        if error:
            localized_warning(self, tr('rename.unable'), error)
            return
        if source == target:
            return
        self.execute_file_rename({source: target})


    def execute_file_rename(self, mapping):
        if self.annotation_persistence.conflicts:
            localized_warning(
                self,
                tr('rename.unavailable'),
                tr('rename.resolveConflicts'),
            )
            return
        if self.file_path in mapping and self.dirty:
            if not self.save_current_annotations_directly():
                return
        old_current = self.file_path
        selected_before = self.selected_file_paths()
        try:
            outcome = self.file_operations.execute('rename', mapping)
        except FileOperationBlocked:
            localized_warning(
                self,
                tr('rename.unavailable'),
                tr('rename.resolveConflicts'),
            )
            return
        except FileOperationError as error:
            localized_warning(
                self,
                tr('rename.failed'),
                str(error),
            )
            return

        # The Qt-free rename is synchronous. Invalidate only after success,
        # before publishing rows, so a rejected rename keeps loading usable.
        self.invalidate_directory_load_for_file_operation()
        renamed = dict(outcome.renamed)
        self.display_adjustment_controller.rename_paths(renamed)
        current_after = renamed.get(old_current, old_current)
        selected_after = {
            renamed.get(path, path)
            for path in selected_before
        }
        self.populate_file_list(self.scan_all_images(self.dir_name))
        if old_current in renamed and current_after in self.m_img_list:
            self.cur_img_idx = self.m_img_list.index(current_after)
            self.load_file(current_after)
        elif current_after in self.m_img_list:
            self.cur_img_idx = self.m_img_list.index(current_after)
            self.update_current_file_marker()
        self.file_list_widget._restore_selection_paths(selected_after)
        self.rescan_annotation_workspace()
        self.refresh_file_list_statuses()
        self.update_file_selection_count()
        self.status(tr('status.renamed', count=len(renamed)))


    def file_item_double_clicked(self, item=None):
        if item is None:
            return
        filename = item.data(Qt.UserRole)
        if not filename:
            filename = item.text()
        filename = ustr(filename)
        if filename not in self.m_img_list:
            return
        if filename:
            self.open_file_list_path(filename)


    def scan_all_images(self, folder_path):
        extensions = tuple(
            '.%s' % fmt.data().decode("ascii").lower()
            for fmt in QImageReader.supportedImageFormats()
        )
        return list(discover_images(folder_path, extensions))


    def file_list_display_path(self, image_path):
        if not self.dir_name:
            return os.path.basename(image_path)

        image_path = os.path.abspath(image_path)
        display_root = os.path.abspath(self.dir_name)
        try:
            relative_path = os.path.relpath(image_path, display_root)
        except ValueError:
            return os.path.basename(image_path)

        if (
            relative_path == os.pardir
            or relative_path.startswith(os.pardir + os.sep)
        ):
            return os.path.basename(image_path)
        return relative_path


    def file_list_item_text(self, image_path):
        return self.file_list_display_path(image_path)


    def update_file_list_item_status(self, image_path, refresh_view=True):
        if not image_path:
            return
        index = getattr(self, '_file_row_by_path', {}).get(image_path)
        if index is None:
            return
        item = self.file_list_widget.item(index)
        if item is None:
            return
        item.setData(Qt.UserRole, image_path)
        annotation_state, review_state, flags = self.file_workspace_state(
            image_path
        )
        item.setData(FILE_ANNOTATION_STATE_ROLE, annotation_state)
        item.setData(FILE_REVIEW_STATE_ROLE, review_state)
        item.setData(FILE_PERSISTENCE_FLAGS_ROLE, flags)
        item.setData(FILE_CATEGORY_LABELS_ROLE, tuple(self.file_annotation_labels(image_path)))
        quality_result = self._quality_result_for_path(image_path)
        from labelimg.image_tools import quality_finding_text
        quality_findings = tuple(
            {
                'code': finding.code,
                'severity': finding.severity,
                'explanation': quality_finding_text(finding),
            }
            for finding in quality_result.findings
        ) if quality_result is not None else ()
        item.setData(FILE_QUALITY_FINDINGS_ROLE, quality_findings)
        item.setText(self.file_list_item_text(image_path))
        details = [image_path]
        if 'dirty' in flags:
            details.append(tr('state.dirty'))
        if 'conflict' in flags:
            details.append(tr('state.conflict'))
        if 'ambiguous' in flags:
            details.append(tr('fileStatus.ambiguous'))
        if 'degraded' in flags:
            details.append(tr('fileStatus.degraded'))
        details.extend(
            finding['explanation'] for finding in quality_findings
        )
        item.setToolTip('\n'.join(details))
        if refresh_view:
            self.apply_file_list_view()


    def refresh_file_list_statuses(self):
        selected_paths = set(self.selected_file_paths())
        focused = self.file_list_widget.currentItem()
        focused_path = focused.data(Qt.UserRole) if focused is not None else None
        self.populate_file_list(
            tuple(self.m_img_list), preserve_query=True
        )
        blocker = QSignalBlocker(self.file_list_widget)
        self.file_list_widget._restore_selection_paths(selected_paths)
        focused_row = self._file_row_by_path.get(focused_path)
        if focused_row is not None:
            self.file_list_widget.setCurrentItem(
                self.file_list_widget.item(focused_row)
            )
        del blocker
        self.update_file_selection_count()

