#!/usr/bin/env python
# -*- coding: utf8 -*-
import os

from labelimg.annotations.domain.model import YoloClassMappingError
from labelimg.annotations.infrastructure.formats.yolo_classes import (
    decode_yolo_classes, is_yolo_class_table, missing_yolo_classes, read_class_content, resolve_yolo_classes,
)

TXT_EXT = '.txt'
ENCODE_METHOD = "utf-8"


def parse_yolo(content):
    """Return review and numbered detection rows, independent of the class map."""
    rows = []
    review = None
    for number, line in enumerate(content.decode("utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if line.casefold().startswith("# labelimg-review:"):
                review = line.partition(":")[2].strip().casefold()
            continue
        try:
            raw_id, *values = line.split()
            index = int(raw_id)
            x, y, w, h = map(float, values)
            # Permit the half-unit errors of six-decimal YOLO serialization.
            if (index < 0 or not 0 <= x <= 1 or not 0 <= y <= 1
                    or not 0 < w <= 1 or not 0 < h <= 1
                    or w / 2 > min(x, 1 - x) + 1e-6
                    or h / 2 > min(y, 1 - y) + 1e-6):
                raise ValueError("invalid detection")
        except ValueError as error:
            raise ValueError(f"Invalid YOLO annotation at line {number}") from error
        rows.append((number, index, x, y, w, h))
    return review, rows


class YOLOWriter:

    def __init__(self, folder_name, filename, img_size, database_src='Unknown', local_img_path=None):
        self.folder_name = folder_name
        self.filename = filename
        self.database_src = database_src
        self.img_size = img_size
        self.box_list = []
        self.local_img_path = local_img_path
        self.verified = False
        self.questioned = False

    def add_bnd_box(self, x_min, y_min, x_max, y_max, name, difficult):
        bnd_box = {'xmin': x_min, 'ymin': y_min, 'xmax': x_max, 'ymax': y_max}
        bnd_box['name'] = name
        bnd_box['difficult'] = difficult
        self.box_list.append(bnd_box)

    def bnd_box_to_yolo_line(self, box, class_list=None):
        if class_list is None:
            class_list = []
        x_min = box['xmin']
        x_max = box['xmax']
        y_min = box['ymin']
        y_max = box['ymax']

        x_center = float((x_min + x_max)) / 2 / self.img_size[1]
        y_center = float((y_min + y_max)) / 2 / self.img_size[0]

        w = float((x_max - x_min)) / self.img_size[1]
        h = float((y_max - y_min)) / self.img_size[0]

        if (not 0 <= x_min < x_max <= self.img_size[1]
                or not 0 <= y_min < y_max <= self.img_size[0]
                or round(w, 6) <= 0 or round(h, 6) <= 0):
            raise ValueError("Invalid YOLO box after coordinate conversion")

        box_name = box['name']
        if box_name not in class_list:
            class_list.append(box_name)

        class_index = class_list.index(box_name)

        return class_index, x_center, y_center, w, h

    def save(self, class_list=None, target_file=None):
        if class_list is None:
            class_list = []

        if target_file is None:
            target_file = self.filename + TXT_EXT
            classes_file = os.path.join(
                os.path.dirname(os.path.abspath(self.filename)),
                "classes.txt",
            )
        else:
            classes_file = os.path.join(
                os.path.dirname(os.path.abspath(target_file)),
                "classes.txt",
            )

        if is_yolo_class_table(target_file):
            raise ValueError("A YOLO class table cannot be used as an annotation")
        lines = [self.bnd_box_to_yolo_line(box, class_list) for box in self.box_list]
        with open(
            target_file,
            'w',
            encoding=ENCODE_METHOD,
        ) as out_file, open(
            classes_file,
            'w',
            encoding=ENCODE_METHOD,
        ) as out_class_file:
            review_state = (
                "questioned" if self.questioned
                else "verified" if self.verified
                else "unreviewed"
            )
            out_file.write("# labelimg-review: %s\n" % review_state)

            for row in lines:
                out_file.write("%d %.6f %.6f %.6f %.6f\n" % row)

            for c in class_list:
                out_class_file.write(c+'\n')



class YoloReader:

    def __init__(self, file_path, image, class_list_path=None, *, class_mapping=None, content=None):
        # shapes type:
        # [label, [(x1,y1), (x2,y2), (x3,y3), (x4,y4)], difficult]
        self.shapes = []
        self.file_path = file_path

        if class_list_path is None:
            dir_path = os.path.dirname(os.path.realpath(self.file_path))
            self.class_list_path = os.path.join(dir_path, "classes.txt")
        else:
            self.class_list_path = class_list_path

        # print (file_path, self.class_list_path)

        if class_list_path is None:
            resolved = class_mapping or resolve_yolo_classes(file_path, allow_missing=True)
            self.class_list_path = resolved.source
            self.classes = list(resolved.names)
            self._class_mapping_paths = resolved.resources
        else:
            table = read_class_content(self.class_list_path)
            self.classes = decode_yolo_classes(table) if table is not None else []
            self._class_mapping_paths = (self.class_list_path,)

        # print (self.classes)

        img_size = [image.height(), image.width(),
                    1 if image.isGrayscale() else 3]

        self.img_size = img_size

        self.verified = False
        self.questioned = False
        if content is None:
            with open(file_path, "rb") as source:
                content = source.read()
        review, rows = parse_yolo(content)
        self.verified = review == "verified"
        self.questioned = review == "questioned"
        for number, index, x, y, width, height in rows:
            shape = self.yolo_line_to_shape(index, x, y, width, height, line_number=number)
            self.add_shape(*shape, False)

    def get_shapes(self):
        return self.shapes

    def add_shape(self, label, x_min, y_min, x_max, y_max, difficult):

        points = [(x_min, y_min), (x_max, y_min), (x_max, y_max), (x_min, y_max)]
        self.shapes.append((label, points, difficult))

    def yolo_line_to_shape(self, class_index, x_center, y_center, w, h, *, line_number=None):
        index = int(class_index)
        if not self.classes:
            raise missing_yolo_classes(
                self.file_path, self._class_mapping_paths, line_number=line_number
            )
        if index < 0 or index >= len(self.classes):
            raise YoloClassMappingError(
                "out_of_range", self.file_path, line_number=line_number,
                class_index=index, class_count=len(self.classes),
                class_list_path=self.class_list_path,
            )
        label = self.classes[index]

        x_min = max(float(x_center) - float(w) / 2, 0)
        x_max = min(float(x_center) + float(w) / 2, 1)
        y_min = max(float(y_center) - float(h) / 2, 0)
        y_max = min(float(y_center) + float(h) / 2, 1)

        # Snap only serialization noise around integral pixels. Keep real
        # subpixel coordinates when reviewing or relabeling existing boxes.
        def pixels(low, high, size):
            values = low * size, high * size
            # Center error plus half the width error at six decimals.
            tolerance = size * (0.5e-6 + 0.25e-6) + 1e-10
            snapped = tuple(round(v) if abs(round(v) - v) <= tolerance else v for v in values)
            return snapped if snapped[0] < snapped[1] else values

        x_min, x_max = pixels(x_min, x_max, self.img_size[1])
        y_min, y_max = pixels(y_min, y_max, self.img_size[0])

        if x_max <= x_min or y_max <= y_min:
            raise ValueError(f"Degenerate YOLO box at line {line_number}")
        return label, x_min, y_min, x_max, y_max
