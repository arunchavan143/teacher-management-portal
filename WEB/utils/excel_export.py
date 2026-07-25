from io import BytesIO
from numbers import Number
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pandas as pd
from flask import send_file

from models.database import get_db
from utils.attendance import build_attendance_export_frame, month_name
from utils.auth import calculate_grade


def _column_name(index):
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _stringify(value):
    if pd.isna(value):
        return ""
    if isinstance(value, Number):
        return value
    return str(value)


def _build_xlsx_dataframe(df, sheet_name):
    rows = [list(df.columns)] + df.astype(object).where(pd.notna(df), None).values.tolist()
    row_count = len(rows)
    col_count = max((len(row) for row in rows), default=0)
    last_cell = f"{_column_name(col_count)}{row_count}" if row_count and col_count else "A1"

    sheet_rows = []
    for row_index, row in enumerate(rows, start=1):
        cells = []
        for col_index, value in enumerate(row, start=1):
            cell_ref = f"{_column_name(col_index)}{row_index}"
            cell_value = _stringify(value)
            if isinstance(cell_value, Number):
                cells.append(f'<c r="{cell_ref}"><v>{cell_value}</v></c>')
            else:
                cells.append(
                    f'<c r="{cell_ref}" t="inlineStr"><is><t>{escape(str(cell_value))}</t></is></c>'
                )
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<dimension ref="A1:{last_cell}"/>'
        '<sheetData>'
        f'{"".join(sheet_rows)}'
        '</sheetData>'
        '</worksheet>'
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )

    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )

    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )

    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types_xml)
        archive.writestr("_rels/.rels", rels_xml)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    output.seek(0)
    return output


def _get_teacher_subjects(cursor, teacher_id):
    cursor.execute("SELECT * FROM subjects WHERE teacher_id = ? ORDER BY name", (teacher_id,))
    return cursor.fetchall()


def _get_teacher_students(cursor, teacher_id):
    cursor.execute("SELECT * FROM students WHERE teacher_id = ? ORDER BY roll_no", (teacher_id,))
    return cursor.fetchall()


def _build_exam_result_frame(cursor, teacher_id, exam_id):
    cursor.execute("SELECT * FROM exams WHERE id = ? AND teacher_id = ?", (exam_id, teacher_id))
    exam = cursor.fetchone()
    if not exam:
        raise ValueError("Exam not found")

    subjects = _get_teacher_subjects(cursor, teacher_id)
    students = _get_teacher_students(cursor, teacher_id)

    cursor.execute(
        '''
        SELECT student_id, subject_id, marks_obtained
        FROM marks
        WHERE exam_id = ?
        ''',
        (exam_id,),
    )
    marks_map = {(row["student_id"], row["subject_id"]): row["marks_obtained"] for row in cursor.fetchall()}

    rows = []
    for student in students:
        row = {"Roll No": student["roll_no"], "Student Name": student["name"]}
        total = 0
        for subject in subjects:
            mark = marks_map.get((student["id"], subject["id"]))
            row[subject["name"]] = mark if mark is not None else ""
            total += float(mark or 0)

        total_possible = float(exam["max_marks"]) * len(subjects)
        percentage = round((total / total_possible) * 100, 2) if total_possible else 0
        grade = calculate_grade(percentage)[0]
        row["Total"] = round(total, 2)
        row["Percentage"] = percentage
        row["Grade"] = grade
        rows.append(row)

    rows.sort(key=lambda item: item["Total"], reverse=True)
    for rank, row in enumerate(rows, 1):
        row["Rank"] = rank

    columns = ["Roll No", "Student Name"] + [subject["name"] for subject in subjects] + ["Total", "Percentage", "Grade", "Rank"]
    return exam, pd.DataFrame(rows, columns=columns)


def _build_consolidated_student_frame(cursor, teacher_id):
    subjects = _get_teacher_subjects(cursor, teacher_id)
    cursor.execute(
        '''
        SELECT *
        FROM exams
        WHERE teacher_id = ?
        ORDER BY COALESCE(exam_date, created_at) DESC, created_at DESC
        ''',
        (teacher_id,),
    )
    exams = cursor.fetchall()
    students = _get_teacher_students(cursor, teacher_id)

    cursor.execute(
        '''
        SELECT exam_id, student_id, subject_id, marks_obtained
        FROM marks
        WHERE student_id IN (SELECT id FROM students WHERE teacher_id = ?)
        ''',
        (teacher_id,),
    )

    marks_map = {}
    for row in cursor.fetchall():
        marks_map.setdefault(row["exam_id"], {}).setdefault(row["student_id"], {})[row["subject_id"]] = row["marks_obtained"]

    rows = []
    for exam in exams:
        for student in students:
            row = {
                "Exam Name": exam["name"],
                "Roll No": student["roll_no"],
                "Student Name": student["name"],
            }
            total = 0
            for subject in subjects:
                mark = marks_map.get(exam["id"], {}).get(student["id"], {}).get(subject["id"])
                row[subject["name"]] = mark if mark is not None else ""
                total += float(mark or 0)

            total_possible = float(exam["max_marks"]) * len(subjects)
            percentage = round((total / total_possible) * 100, 2) if total_possible else 0
            row["Total"] = round(total, 2)
            row["Percentage"] = percentage
            row["Grade"] = calculate_grade(percentage)[0]
            rows.append(row)

    columns = ["Exam Name", "Roll No", "Student Name"] + [subject["name"] for subject in subjects] + ["Total", "Percentage", "Grade"]
    return pd.DataFrame(rows, columns=columns)


def export_attendance(teacher_id, month=None, year=None):
    conn = get_db()
    cursor = conn.cursor()
    if year is None or month is None:
        from datetime import date as _date

        today = _date.today()
        year = today.year
        month = today.month

    register, df = build_attendance_export_frame(cursor, teacher_id, year, month)
    conn.close()

    output = _build_xlsx_dataframe(df, "Attendance")
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f"Attendance_{month_name(register['month'])}_{register['year']}.xlsx",
    )


def export_marks(teacher_id, exam_id=None):
    if not exam_id:
        raise ValueError("An exam must be selected to export the result report")

    conn = get_db()
    cursor = conn.cursor()
    exam, df = _build_exam_result_frame(cursor, teacher_id, exam_id)
    conn.close()

    output = _build_xlsx_dataframe(df, "Exam Result")
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='Exam_Result.xlsx',
    )


def export_fees(teacher_id):
    conn = get_db()
    query = '''
        SELECT s.roll_no, s.name, f.annual_fee, f.paid_amount, (f.annual_fee - f.paid_amount) AS remaining_fee
        FROM fees f
        JOIN students s ON f.student_id = s.id
        WHERE f.teacher_id = ?
        ORDER BY s.roll_no
    '''
    df = pd.read_sql_query(query, conn, params=[teacher_id])
    conn.close()

    output = _build_xlsx_dataframe(df, "Fees")
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='Fees.xlsx',
    )


def export_student_report(teacher_id):
    conn = get_db()
    cursor = conn.cursor()
    df = _build_consolidated_student_frame(cursor, teacher_id)
    conn.close()

    output = _build_xlsx_dataframe(df, "Consolidated Result")
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='Student_Report.xlsx',
    )
