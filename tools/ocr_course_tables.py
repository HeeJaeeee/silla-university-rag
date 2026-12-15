"""Extract OCR candidates for the official Silla University course tables."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import sys

from PIL import Image, ImageOps
import pymupdf
from tesserocr import PSM, PyTessBaseAPI


SOURCE_SHA256 = "f1d8cf9e400a41206164061c3278fb9238c8883a9a664f8314a15278367cd200"

# Row boundaries measured on the original 1517 × 2142 embedded images.
# Each group starts and ends at the first and last course cells of a study year.
ROW_EDGES = {
    131: (
        (398, 437, 489, 541, 594, 646, 698, 752, 803),
        (841, 880, 918, 957, 995, 1034, 1072),
        (1110, 1150, 1187, 1226, 1264, 1303, 1341),
        (1380, 1417, 1457, 1494, 1533, 1571, 1610),
    ),
    133: (
        (421, 461, 512, 564, 618, 669, 721, 775, 826),
        (866, 903, 943, 980, 1019, 1057, 1096, 1134),
        (1173, 1210, 1250, 1287, 1326, 1364, 1403, 1441),
        (1480, 1517, 1557, 1594, 1633, 1671, 1710),
    ),
    135: (
        (421, 461, 512, 566, 618, 669, 723, 775, 828),
        (866, 905, 943, 982, 1019, 1059, 1098, 1135),
        (1175, 1212, 1251, 1289, 1328, 1366, 1405, 1444),
        (1482, 1521, 1558, 1598, 1635),
    ),
    137: (
        (421, 461, 512, 564, 618, 669, 721, 775, 826),
        (864, 903, 941, 980, 1019, 1057, 1096, 1134),
        (1173, 1210, 1250, 1287, 1326, 1364, 1403),
        (1441, 1480, 1517, 1557, 1594, 1633),
    ),
    139: (
        (389, 427, 466, 503, 541, 580, 618, 657, 694),
        (733, 771, 809, 848, 885, 925, 962, 1000, 1039),
        (1076, 1116, 1153, 1191, 1230, 1267, 1307),
        (1344, 1382, 1421, 1458, 1498),
    ),
}

# Left and right semesters share the category column.
STANDARD_COLUMNS = (
    {"category": (215, 346), "code": (351, 412), "name": (413, 644), "credits": (709, 751)},
    {"category": (215, 346), "code": (872, 933), "name": (934, 1165), "credits": (1230, 1272)},
)
CONVERGENCE_COLUMNS = (
    {"category": (213, 344), "code": (349, 411), "name": (412, 641), "credits": (706, 755)},
    {"category": (213, 344), "code": (874, 935), "name": (936, 1165), "credits": (1230, 1272)},
)


def recognize(api, image, field, bounds):
    left, top, right, bottom = bounds
    cell = image.crop((left + 3, top + 3, right - 2, bottom - 2))
    cell = ImageOps.autocontrast(cell).resize((cell.width * 3, cell.height * 3), Image.Resampling.LANCZOS)
    cell = ImageOps.expand(cell, border=16, fill=255)
    if field == "credits":
        whitelist = "0123456789."
    elif field == "code":
        whitelist = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    else:
        whitelist = ""
    api.SetVariable("tessedit_char_whitelist", whitelist)
    api.SetPageSegMode(PSM.SINGLE_BLOCK if field == "name" else PSM.SINGLE_LINE)
    api.SetImage(cell)
    return " ".join(api.GetUTF8Text().split()), api.MeanTextConf()


def extract(pdf, tessdata):
    source = pdf.read_bytes()
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise ValueError("The PDF digest differs from the edition used to measure cell coordinates.")

    with pymupdf.open(stream=source, filetype="pdf") as document:
        with PyTessBaseAPI(path=str(tessdata), lang="kor+eng") as api:
            for page, groups in ROW_EDGES.items():
                image_ref, *_ = document[page - 1].get_images()[0]
                encoded = document.extract_image(image_ref)["image"]
                image = Image.open(io.BytesIO(encoded)).convert("L")
                columns = CONVERGENCE_COLUMNS if page == 139 else STANDARD_COLUMNS
                for year, edges in enumerate(groups, start=1):
                    for row, (top, bottom) in enumerate(zip(edges, edges[1:]), start=1):
                        for semester, fields in enumerate(columns, start=1):
                            cells = {
                                name: recognize(api, image, name, (left, top, right, bottom))
                                for name, (left, right) in fields.items()
                            }
                            yield {
                                "page": page,
                                "year": year,
                                "row": row,
                                "semester": semester,
                                **{name: value for name, (value, _) in cells.items()},
                                "confidence": {name: score for name, (_, score) in cells.items()},
                            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--tessdata", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="Path for unreviewed JSON candidates")
    args = parser.parse_args()
    if args.output.resolve() == (Path(__file__).resolve().parents[1] / "data" / "course_rows.json"):
        parser.error("Choose a separate file for unreviewed OCR candidates.")
    try:
        rows = list(extract(args.pdf, args.tessdata))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(rows)} semester-row OCR candidates in {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
