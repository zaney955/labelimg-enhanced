#!/usr/bin/env python
# -*- coding: utf8 -*-
from xml.etree import ElementTree
from xml.etree.ElementTree import Element, SubElement
import os
import math
from labelimg.platform.text import native_text


XML_EXT = '.xml'
ENCODE_METHOD = "utf-8"

class PascalVocWriter:

    def __init__(self, folder_name, filename, img_size, database_src='Unknown', local_img_path=None):
        self.folder_name = folder_name
        self.filename = filename
        self.database_src = database_src
        self.img_size = img_size
        self.box_list = []
        self.local_img_path = local_img_path
        self.verified = False
        self.questioned = False

    def prettify(self, elem):
        """
            Return a pretty-printed XML string for the Element.
        """
        ElementTree.indent(elem, space="\t")
        return ElementTree.tostring(elem, encoding=ENCODE_METHOD) + b"\n"

    def gen_xml(self):
        """
            Return XML root
        """
        # Check conditions
        if self.filename is None or \
                self.folder_name is None or \
                self.img_size is None:
            return None

        top = Element('annotation')
        if self.verified:
            top.set('verified', 'yes')
        elif self.questioned:
            top.set('verified', 'no')

        folder = SubElement(top, 'folder')
        folder.text = self.folder_name

        filename = SubElement(top, 'filename')
        filename.text = self.filename

        if self.local_img_path is not None:
            local_img_path = SubElement(top, 'path')
            local_img_path.text = self.local_img_path

        source = SubElement(top, 'source')
        database = SubElement(source, 'database')
        database.text = self.database_src

        size_part = SubElement(top, 'size')
        width = SubElement(size_part, 'width')
        height = SubElement(size_part, 'height')
        depth = SubElement(size_part, 'depth')
        width.text = str(self.img_size[1])
        height.text = str(self.img_size[0])
        if len(self.img_size) == 3:
            depth.text = str(self.img_size[2])
        else:
            depth.text = '1'

        segmented = SubElement(top, 'segmented')
        segmented.text = '0'
        return top

    def add_bnd_box(self, x_min, y_min, x_max, y_max, name, difficult):
        bnd_box = {'xmin': x_min, 'ymin': y_min, 'xmax': x_max, 'ymax': y_max}
        bnd_box['name'] = name
        bnd_box['difficult'] = difficult
        self.box_list.append(bnd_box)

    def append_objects(self, top):
        for each_object in self.box_list:
            object_item = SubElement(top, 'object')
            name = SubElement(object_item, 'name')
            name.text = native_text(each_object['name'])
            pose = SubElement(object_item, 'pose')
            pose.text = "Unspecified"
            truncated = SubElement(object_item, 'truncated')
            if int(float(each_object['ymax'])) == int(float(self.img_size[0])) or (int(float(each_object['ymin'])) == 1):
                truncated.text = "1"  # max == height or min
            elif (int(float(each_object['xmax'])) == int(float(self.img_size[1]))) or (int(float(each_object['xmin'])) == 1):
                truncated.text = "1"  # max == width or min
            else:
                truncated.text = "0"
            difficult = SubElement(object_item, 'difficult')
            difficult.text = str(bool(each_object['difficult']) & 1)
            bnd_box = SubElement(object_item, 'bndbox')
            x_min = SubElement(bnd_box, 'xmin')
            x_min.text = str(each_object['xmin'])
            y_min = SubElement(bnd_box, 'ymin')
            y_min.text = str(each_object['ymin'])
            x_max = SubElement(bnd_box, 'xmax')
            x_max.text = str(each_object['xmax'])
            y_max = SubElement(bnd_box, 'ymax')
            y_max.text = str(each_object['ymax'])

    def save(self, target_file=None):
        root = self.gen_xml()
        self.append_objects(root)
        content = self.prettify(root)
        with open(target_file or self.filename + XML_EXT, "wb") as stream:
            stream.write(content)


def parse_voc(content):
    """Validate all objects before exposing the document to any consumer."""
    try:
        root = ElementTree.fromstring(content)
    except LookupError as error:
        raise ValueError(str(error)) from error
    if root.tag != "annotation":
        raise ValueError("Pascal VOC root element must be annotation")
    shapes = []
    for index, obj in enumerate(root.findall("object"), start=1):
        field = "name"
        try:
            label = obj.findtext(field, "")
            if not label.strip():
                raise ValueError("empty label")
            field = "difficult"
            flag = int(obj.findtext(field, "0"))
            if flag not in (0, 1):
                raise ValueError("expected 0 or 1")
            coordinates = []
            for field in ("xmin", "ymin", "xmax", "ymax"):
                value = float(obj.findtext("bndbox/" + field, ""))
                if not math.isfinite(value):
                    raise ValueError("non-finite coordinate")
                coordinates.append(int(value))
            left, top, right, bottom = coordinates
            field = "bndbox"
            if right < left or bottom < top:
                raise ValueError("inverted box")
        except ValueError as error:
            raise ValueError(f"Pascal VOC object {index}, {field}: {error}") from error
        points = [(left, top), (right, top), (right, bottom), (left, bottom)]
        shapes.append((label, points, bool(flag)))
    return root.attrib.get("verified"), shapes


class PascalVocReader:
    def __init__(self, file_path, *, content=None):
        self.file_path = os.fspath(file_path)
        if not self.file_path.lower().endswith(XML_EXT):
            raise ValueError("Unsupported file format")
        if content is None:
            with open(file_path, "rb") as source:
                content = source.read()
        review, self.shapes = parse_voc(content)
        self.verified = review == "yes"
        self.questioned = review == "no"

    def get_shapes(self):
        return self.shapes
