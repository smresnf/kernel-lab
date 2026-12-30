"""Offline STEP Part 21 entity counts. Declared entities do not imply imported topology."""

import argparse
import re
from collections import Counter
from pathlib import Path

from kernel_lab.insights.catalog import index

# Skip comments and quoted labels before counting entities, including complex instances.
NON_CODE = re.compile(rb"/\*.*?\*/|'(?:''|[^'])*'|\"[^\"]*\"", re.S)
ENTITY = re.compile(rb"\b([A-Z][A-Z0-9_]*)\s*\(")
FEATURES = (
    "ADVANCED_FACE",
    "EDGE_CURVE",
    "PCURVE",
    "PARABOLA",
    "HYPERBOLA",
    "ELLIPSE",
    "CIRCLE",
    "TRIMMED_CURVE",
    "SEAM_CURVE",
    "SURFACE_OF_REVOLUTION",
    "CYLINDRICAL_SURFACE",
    "B_SPLINE_CURVE_WITH_KNOTS",
    "B_SPLINE_SURFACE_WITH_KNOTS",
)


def entities(stream, options):
    if stream.seek(0, 2) > 128 * 1024**2:
        raise ValueError("STEP example supports up to 128 MiB per input")
    stream.seek(0)
    text = NON_CODE.sub(b" ", stream.read()).upper()
    sections = re.findall(rb"\bDATA\s*;(.*?)\bENDSEC\s*;", text, re.S)
    if not sections or b"END-ISO-10303-21;" not in text:
        raise ValueError("Expected STEP Part 21 DATA section")
    counts = Counter(x.decode() for section in sections for x in ENTITY.findall(section))
    return {"step." + key: counts[key] for key in FEATURES}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Frozen suite or sample manifest")
    parser.add_argument("resource")
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    print(index(**vars(parser.parse_args()), extractor="step-entity-v1", analyze=entities))
