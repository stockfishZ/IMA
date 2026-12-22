"""Backward-compatibility re-export shim for ``ima.vision.guide_grammar``."""

from ima.vision.guide_grammar import (
    ANNOTATE_SCREEN_TOOL_SCHEMA, COORDINATE_SPACES, DEFAULT_COLOR, GRID_MAX,
    GUIDE_COLORS, INSPECT_REGION_TOOL_SCHEMA, MAX_ANNOTATIONS, MAX_LABEL_LENGTH,
    MAX_STEP, MAX_WIDTH, MIN_ALPHA, AnnotationKind, GuideAnnotation,
    _normalize_kind, asks_for_secret, map_annotation_to_rect,
    map_annotations_to_rect, parse_annotation_dict, parse_annotation_line,
    parse_annotations, rect_from_window_bounds, resolve_color,
    resolve_element_annotations, strip_links,
)

__all__ = [
    "ANNOTATE_SCREEN_TOOL_SCHEMA", "COORDINATE_SPACES", "DEFAULT_COLOR", "GRID_MAX",
    "GUIDE_COLORS", "INSPECT_REGION_TOOL_SCHEMA", "MAX_ANNOTATIONS", "MAX_LABEL_LENGTH",
    "MAX_STEP", "MAX_WIDTH", "MIN_ALPHA", "AnnotationKind", "GuideAnnotation",
    "_normalize_kind", "asks_for_secret", "map_annotation_to_rect",
    "map_annotations_to_rect", "parse_annotation_dict", "parse_annotation_line",
    "parse_annotations", "rect_from_window_bounds", "resolve_color",
    "resolve_element_annotations", "strip_links",
]
