import sqlite3
from datetime import date, datetime
from pathlib import Path

from flask import Blueprint, current_app, flash, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename

from models.database import get_db
from utils.attendance import (
    MONTH_OPTIONS,
    build_month_register,
    build_student_attendance_history,
    fetch_month_holidays,
    month_bounds,
    month_days,
    normalize_status,
)
from utils.auth import calculate_grade, login_required
from utils.excel_export import export_attendance, export_fees, export_marks, export_student_report

main_bp = Blueprint('main', __name__)


def _save_upload(file, subfolder):
    filename = secure_filename(file.filename or '')
    if not filename:
        raise ValueError("Invalid filename")

    unique_name = f"{datetime.now().timestamp()}_{filename}"
    upload_dir = Path(current_app.root_path) / 'static' / 'uploads' / subfolder
    upload_dir.mkdir(parents=True, exist_ok=True)

    file.save(upload_dir / unique_name)
    return f"uploads/{subfolder}/{unique_name}"


def _delete_student_records(cursor, teacher_id, student_id):
    cursor.execute("SELECT id FROM fees WHERE teacher_id = ? AND student_id = ?", (teacher_id, student_id))
    fee_ids = [row['id'] for row in cursor.fetchall()]
    for fee_id in fee_ids:
        cursor.execute("DELETE FROM fee_transactions WHERE fee_id = ?", (fee_id,))

    cursor.execute("DELETE FROM attendance WHERE teacher_id = ? AND student_id = ?", (teacher_id, student_id))
    cursor.execute("DELETE FROM marks WHERE student_id = ?", (student_id,))
    cursor.execute("DELETE FROM fees WHERE teacher_id = ? AND student_id = ?", (teacher_id, student_id))
    cursor.execute("DELETE FROM students WHERE teacher_id = ? AND id = ?", (teacher_id, student_id))


def _get_teacher_subjects(cursor, teacher_id):
    cursor.execute("SELECT * FROM subjects WHERE teacher_id = ? ORDER BY name", (teacher_id,))
    return cursor.fetchall()


def _get_teacher_students(cursor, teacher_id):
    cursor.execute(
        '''
        SELECT *
        FROM students
        WHERE teacher_id = ?
        ORDER BY roll_no
        ''',
        (teacher_id,),
    )
    return cursor.fetchall()


def _get_teacher_exams(cursor, teacher_id):
    cursor.execute(
        '''
        SELECT *
        FROM exams
        WHERE teacher_id = ?
        ORDER BY COALESCE(exam_date, created_at) DESC, created_at DESC
        ''',
        (teacher_id,),
    )
    return cursor.fetchall()


def _get_teacher_notes(cursor, teacher_id, note_type=None):
    query = "SELECT * FROM notes WHERE teacher_id = ?"
    params = [teacher_id]
    if note_type:
        query += " AND note_type = ?"
        params.append(note_type)
    query += " ORDER BY is_pinned DESC, COALESCE(updated_at, uploaded_at) DESC, uploaded_at DESC"
    cursor.execute(query, params)
    return cursor.fetchall()


def _build_mark_matrix(cursor, teacher_id, exam_id):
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
    marks = {(row['student_id'], row['subject_id']): row['marks_obtained'] for row in cursor.fetchall()}
    return subjects, students, marks


def _build_exam_results(cursor, teacher_id, exam_id):
    cursor.execute("SELECT * FROM exams WHERE id = ? AND teacher_id = ?", (exam_id, teacher_id))
    exam = cursor.fetchone()
    if not exam:
        return None, []

    subjects = _get_teacher_subjects(cursor, teacher_id)
    students = _get_teacher_students(cursor, teacher_id)
    subject_count = len(subjects)

    if subject_count == 0:
        return exam, []

    cursor.execute(
        '''
        SELECT student_id, subject_id, marks_obtained
        FROM marks
        WHERE exam_id = ?
        ''',
        (exam_id,),
    )
    marks_map = {(row['student_id'], row['subject_id']): row['marks_obtained'] for row in cursor.fetchall()}

    results = []
    for student in students:
        subject_marks = []
        total = 0
        for subject in subjects:
            mark = marks_map.get((student['id'], subject['id']))
            subject_marks.append({'subject_id': subject['id'], 'subject_name': subject['name'], 'marks': mark})
            total += float(mark or 0)

        total_possible = float(exam['max_marks']) * subject_count
        percentage = round((total / total_possible) * 100, 2) if total_possible else 0
        grade, remark = calculate_grade(percentage)
        results.append(
            {
                'student_id': student['id'],
                'roll_no': student['roll_no'],
                'name': student['name'],
                'subject_marks': subject_marks,
                'total': round(total, 2),
                'percentage': percentage,
                'grade': grade,
                'remark': remark,
            }
        )

    results.sort(key=lambda row: row['total'], reverse=True)
    for rank, row in enumerate(results, 1):
        row['rank'] = rank

    return exam, results


def _build_student_history(cursor, teacher_id, student_id):
    cursor.execute("SELECT * FROM students WHERE id = ? AND teacher_id = ?", (student_id, teacher_id))
    student = cursor.fetchone()
    if not student:
        return None, []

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

    cursor.execute(
        '''
        SELECT exam_id, subject_id, marks_obtained
        FROM marks
        WHERE student_id = ?
        ''',
        (student_id,),
    )
    marks_map = {}
    for row in cursor.fetchall():
        marks_map.setdefault(row['exam_id'], {})[row['subject_id']] = row['marks_obtained']

    history = []
    for exam in exams:
        subject_marks = []
        total = 0
        for subject in subjects:
            mark = marks_map.get(exam['id'], {}).get(subject['id'])
            subject_marks.append({'subject_id': subject['id'], 'subject_name': subject['name'], 'marks': mark})
            total += float(mark or 0)

        subject_count = len(subjects)
        total_possible = float(exam['max_marks']) * subject_count
        percentage = round((total / total_possible) * 100, 2) if total_possible else 0
        grade, remark = calculate_grade(percentage)
        history.append(
            {
                'exam_id': exam['id'],
                'exam_name': exam['name'],
                'exam_date': exam['exam_date'],
                'subject_marks': subject_marks,
                'total': round(total, 2),
                'percentage': percentage,
                'grade': grade,
                'remark': remark,
                'max_marks_per_subject': exam['max_marks'],
                'total_possible': total_possible,
            }
        )

    return student, history


def _build_dashboard_feed(cursor, teacher_id):
    activities = []

    cursor.execute(
        '''
        SELECT COALESCE(attendance_date, date) AS activity_date, COUNT(*) AS total
        FROM attendance
        WHERE teacher_id = ?
        GROUP BY COALESCE(attendance_date, date)
        ORDER BY activity_date DESC
        LIMIT 1
        ''',
        (teacher_id,),
    )
    attendance_row = cursor.fetchone()
    if attendance_row:
        activities.append(
            {
                'label': 'Attendance Saved',
                'detail': f"{attendance_row['total']} attendance entries on {attendance_row['activity_date']}",
                'when': attendance_row['activity_date'],
                'icon': 'bi-calendar2-check',
            }
        )

    cursor.execute(
        '''
        SELECT MAX(created_at) AS updated_at, COUNT(*) AS total
        FROM marks
        WHERE student_id IN (SELECT id FROM students WHERE teacher_id = ?)
        ''',
        (teacher_id,),
    )
    marks_row = cursor.fetchone()
    if marks_row and marks_row['updated_at']:
        activities.append(
            {
                'label': 'Marks Updated',
                'detail': f"{marks_row['total']} marks records available",
                'when': marks_row['updated_at'],
                'icon': 'bi-pen-fill',
            }
        )

    cursor.execute(
        '''
        SELECT MAX(updated_at) AS updated_at, COUNT(*) AS total
        FROM fees
        WHERE teacher_id = ?
        ''',
        (teacher_id,),
    )
    fee_row = cursor.fetchone()
    if fee_row and fee_row['updated_at']:
        activities.append(
            {
                'label': 'Fees Updated',
                'detail': f"{fee_row['total']} fee records present",
                'when': fee_row['updated_at'],
                'icon': 'bi-cash-coin',
            }
        )

    cursor.execute(
        '''
        SELECT COALESCE(updated_at, uploaded_at) AS updated_at, title
        FROM notes
        WHERE teacher_id = ?
        ORDER BY COALESCE(updated_at, uploaded_at) DESC
        LIMIT 1
        ''',
        (teacher_id,),
    )
    note_row = cursor.fetchone()
    if note_row:
        activities.append(
            {
                'label': 'Notes Uploaded',
                'detail': note_row['title'],
                'when': note_row['updated_at'],
                'icon': 'bi-stickies-fill',
            }
        )

    activities.sort(key=lambda item: item['when'], reverse=True)
    return activities[:4]


def _search_scope(cursor, teacher_id, query):
    like = f"%{query.lower()}%"

    cursor.execute(
        '''
        SELECT id, roll_no, name, father_name, mother_name, phone
        FROM students
        WHERE teacher_id = ?
          AND (
              LOWER(name) LIKE ?
              OR CAST(roll_no AS TEXT) LIKE ?
              OR LOWER(COALESCE(father_name, '')) LIKE ?
              OR LOWER(COALESCE(mother_name, '')) LIKE ?
              OR LOWER(COALESCE(phone, '')) LIKE ?
          )
        ORDER BY roll_no
        ''',
        (teacher_id, like, like, like, like, like),
    )
    students = cursor.fetchall()

    cursor.execute(
        '''
        SELECT id, name
        FROM subjects
        WHERE teacher_id = ? AND LOWER(name) LIKE ?
        ORDER BY name
        ''',
        (teacher_id, like),
    )
    subjects = cursor.fetchall()

    cursor.execute(
        '''
        SELECT id, name, max_marks, exam_date
        FROM exams
        WHERE teacher_id = ? AND LOWER(name) LIKE ?
        ORDER BY COALESCE(exam_date, created_at) DESC
        ''',
        (teacher_id, like),
    )
    exams = cursor.fetchall()

    cursor.execute(
        '''
        SELECT id, title, note_type, is_pinned, COALESCE(updated_at, uploaded_at) AS note_date
        FROM notes
        WHERE teacher_id = ?
          AND (LOWER(title) LIKE ? OR LOWER(COALESCE(content, '')) LIKE ?)
        ORDER BY is_pinned DESC, note_date DESC
        ''',
        (teacher_id, like, like),
    )
    notes = cursor.fetchall()

    return students, subjects, exams, notes


@main_bp.route('/dashboard')
@login_required(role='teacher')
def dashboard():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) AS total FROM students WHERE teacher_id = ?", (teacher_id,))
    total_students = cursor.fetchone()['total']

    cursor.execute("SELECT COUNT(*) AS total FROM subjects WHERE teacher_id = ?", (teacher_id,))
    total_subjects = cursor.fetchone()['total']

    today = date.today()
    today_iso = today.isoformat()
    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM attendance a
        WHERE a.teacher_id = ?
          AND COALESCE(a.attendance_date, a.date) = ?
          AND a.status = 'P'
          AND NOT EXISTS (
              SELECT 1
              FROM holidays h
              WHERE h.teacher_id = a.teacher_id
                AND h.holiday_date = COALESCE(a.attendance_date, a.date)
          )
        ''',
        (teacher_id, today_iso),
    )
    attendance_today = cursor.fetchone()['total']

    cursor.execute(
        '''
        SELECT COALESCE(SUM(CASE WHEN annual_fee > paid_amount THEN annual_fee - paid_amount ELSE 0 END), 0) AS pending
        FROM fees
        WHERE teacher_id = ?
        ''',
        (teacher_id,),
    )
    fees_pending = cursor.fetchone()['pending']

    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM exams
        WHERE teacher_id = ? AND exam_date IS NOT NULL AND exam_date >= ?
        ''',
        (teacher_id, today_iso),
    )
    upcoming_exams = cursor.fetchone()['total']

    register_conn = get_db()
    register_cursor = register_conn.cursor()
    current_register = build_month_register(register_cursor, teacher_id, today.year, today.month)
    register_conn.close()

    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM attendance
        WHERE teacher_id = ?
          AND COALESCE(attendance_date, date) = ?
          AND status = 'P'
        ''',
        (teacher_id, today_iso),
    )
    present_today = cursor.fetchone()['total'] if today.month == date.today().month and today.year == date.today().year else 0

    cursor.execute(
        '''
        SELECT id, name, exam_date
        FROM exams
        WHERE teacher_id = ? AND exam_date IS NOT NULL AND exam_date >= ?
        ORDER BY exam_date ASC
        LIMIT 5
        ''',
        (teacher_id, today_iso),
    )
    upcoming_exam_list = cursor.fetchall()

    cursor.execute(
        '''
        SELECT id, holiday_date, holiday_name
        FROM holidays
        WHERE teacher_id = ? AND holiday_date >= ?
        ORDER BY holiday_date ASC
        LIMIT 5
        ''',
        (teacher_id, today_iso),
    )
    upcoming_holidays = cursor.fetchall()

    cursor.execute(
        '''
        SELECT roll_no, name, created_at
        FROM students
        WHERE teacher_id = ?
        ORDER BY created_at DESC
        LIMIT 5
        ''',
        (teacher_id,),
    )
    recent_students = cursor.fetchall()

    pinned_notes = _get_teacher_notes(cursor, teacher_id)
    pinned_notes = [note for note in pinned_notes if int(note['is_pinned'] or 0)][:4]
    recent_activities = _build_dashboard_feed(cursor, teacher_id)

    cursor.execute(
        '''
        SELECT title, COALESCE(updated_at, uploaded_at) AS note_date
        FROM notes
        WHERE teacher_id = ?
          AND note_type = 'quick'
        ORDER BY COALESCE(updated_at, uploaded_at) DESC
        LIMIT 4
        ''',
        (teacher_id,),
    )
    reminders = cursor.fetchall()

    conn.close()
    return render_template(
        'teacher/dashboard.html',
        total_students=total_students,
        total_subjects=total_subjects,
        attendance_today=attendance_today,
        present_today=present_today,
        fees_pending=fees_pending,
        upcoming_exams=upcoming_exams,
        monthly_attendance=current_register['summary']['average_attendance'],
        recent_students=recent_students,
        upcoming_exam_list=upcoming_exam_list,
        upcoming_holidays=upcoming_holidays,
        pinned_notes=pinned_notes,
        recent_activities=recent_activities,
        reminders=reminders,
        today=today,
    )


@main_bp.route('/search')
@login_required(role='teacher')
def search():
    teacher_id = session['user_id']
    query = request.args.get('q', '').strip()
    conn = get_db()
    cursor = conn.cursor()

    students = subjects = exams = notes = []
    if query:
        students, subjects, exams, notes = _search_scope(cursor, teacher_id, query)
    conn.close()

    return render_template(
        'teacher/search.html',
        query=query,
        students=students,
        subjects=subjects,
        exams=exams,
        notes=notes,
    )


@main_bp.route('/profile', methods=['GET', 'POST'])
@login_required(role='teacher')
def profile():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        action = request.form.get('action', 'update_profile')

        if action == 'update_profile':
            cursor.execute(
                '''
                UPDATE teachers
                SET name = ?, school_name = ?, mobile = ?, class_name = ?, division = ?, academic_year = ?
                WHERE id = ?
                ''',
                (
                    request.form['name'].strip(),
                    request.form['school_name'].strip(),
                    request.form['mobile'].strip(),
                    request.form['class_name'].strip(),
                    request.form['division'].strip(),
                    request.form['academic_year'].strip(),
                    teacher_id,
                ),
            )
            conn.commit()
            session['teacher_name'] = request.form['name'].strip()
            flash('Profile updated successfully.', 'success')

        elif action == 'change_password':
            new_password = request.form.get('new_password', '').strip()
            confirm_password = request.form.get('confirm_password', '').strip()
            if len(new_password) < 6:
                flash('Password must be at least 6 characters.', 'danger')
            elif new_password != confirm_password:
                flash('Password confirmation does not match.', 'danger')
            else:
                password_hash = generate_password_hash(new_password)
                cursor.execute("UPDATE teachers SET password = ? WHERE id = ?", (password_hash, teacher_id))
                cursor.execute("UPDATE users SET password = ? WHERE teacher_id = ?", (password_hash, teacher_id))
                conn.commit()
                flash('Password updated successfully.', 'success')

    cursor.execute("SELECT * FROM teachers WHERE id = ?", (teacher_id,))
    teacher = cursor.fetchone()
    cursor.execute("SELECT * FROM subjects WHERE teacher_id = ? ORDER BY name", (teacher_id,))
    subjects = cursor.fetchall()
    conn.close()

    return render_template('teacher/profile.html', teacher=teacher, subjects=subjects)


@main_bp.route('/students', methods=['GET', 'POST'])
@login_required(role='teacher')
def students():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        action = request.form.get('action')

        try:
            if action == 'add':
                cursor.execute(
                    '''
                    INSERT INTO students (teacher_id, roll_no, name, father_name, mother_name, phone)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        teacher_id,
                        int(request.form['roll_no']),
                        request.form['name'].strip(),
                        request.form.get('father_name', '').strip(),
                        request.form.get('mother_name', '').strip(),
                        request.form.get('phone', '').strip(),
                    ),
                )
                student_id = cursor.lastrowid
                cursor.execute(
                    '''
                    SELECT annual_fee
                    FROM fees
                    WHERE teacher_id = ? AND annual_fee > 0
                    ORDER BY updated_at DESC
                    LIMIT 1
                    ''',
                    (teacher_id,),
                )
                baseline_fee = cursor.fetchone()
                if baseline_fee:
                    cursor.execute(
                        '''
                        INSERT INTO fees (teacher_id, student_id, annual_fee, paid_amount)
                        VALUES (?, ?, ?, 0)
                        ON CONFLICT(teacher_id, student_id) DO UPDATE SET
                            annual_fee = excluded.annual_fee,
                            updated_at = CURRENT_TIMESTAMP
                        ''',
                        (teacher_id, student_id, float(baseline_fee['annual_fee'])),
                    )
                conn.commit()
                flash('Student added successfully.', 'success')

            elif action == 'edit':
                cursor.execute(
                    '''
                    UPDATE students
                    SET roll_no = ?, name = ?, father_name = ?, mother_name = ?, phone = ?
                    WHERE id = ? AND teacher_id = ?
                    ''',
                    (
                        int(request.form['roll_no']),
                        request.form['name'].strip(),
                        request.form.get('father_name', '').strip(),
                        request.form.get('mother_name', '').strip(),
                        request.form.get('phone', '').strip(),
                        int(request.form['student_id']),
                        teacher_id,
                    ),
                )
                conn.commit()
                flash('Student updated successfully.', 'success')

            elif action == 'delete':
                _delete_student_records(cursor, teacher_id, int(request.form['student_id']))
                conn.commit()
                flash('Student deleted successfully.', 'success')

        except ValueError as error:
            flash(str(error), 'danger')
        except sqlite3.IntegrityError:
            flash('Roll number already exists for this teacher.', 'danger')

    cursor.execute(
        '''
        SELECT
            s.*,
            COALESCE(f.annual_fee, 0) AS annual_fee,
            COALESCE(f.paid_amount, 0) AS paid_amount,
            COALESCE(f.annual_fee - f.paid_amount, 0) AS remaining_fee
        FROM students s
        LEFT JOIN fees f ON f.student_id = s.id AND f.teacher_id = s.teacher_id
        WHERE s.teacher_id = ?
        ORDER BY s.roll_no
        ''',
        (teacher_id,),
    )
    students_list = cursor.fetchall()
    conn.close()

    return render_template('teacher/students.html', students=students_list)


@main_bp.route('/student/<int:student_id>')
@login_required(role='teacher')
def student_profile(student_id):
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    student, exam_history = _build_student_history(cursor, teacher_id, student_id)
    if not student:
        conn.close()
        flash('Student not found.', 'danger')
        return redirect(url_for('main.students'))

    _, attendance_history, attendance_summary = build_student_attendance_history(cursor, teacher_id, student_id)
    attendance_pct = attendance_summary['attendance_pct']

    cursor.execute("SELECT * FROM fees WHERE teacher_id = ? AND student_id = ?", (teacher_id, student_id))
    fee = cursor.fetchone()
    teacher_notes = _get_teacher_notes(cursor, teacher_id)[:6]
    pinned_notes = [note for note in teacher_notes if int(note['is_pinned'] or 0)]

    conn.close()
    return render_template(
        'teacher/student_profile.html',
        student=student,
        attendance_pct=attendance_pct,
        fee=fee,
        exam_history=exam_history,
        attendance_history=attendance_history,
        teacher_notes=teacher_notes,
        pinned_notes=pinned_notes,
    )


@main_bp.route('/subjects', methods=['GET', 'POST'])
@login_required(role='teacher')
def subjects():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        action = request.form.get('action')
        subject_name = request.form.get('name', '').strip()

        try:
            if action == 'add' and subject_name:
                cursor.execute("INSERT INTO subjects (teacher_id, name) VALUES (?, ?)", (teacher_id, subject_name))
                conn.commit()
                flash('Subject added successfully.', 'success')

            elif action == 'edit':
                cursor.execute(
                    "UPDATE subjects SET name = ? WHERE id = ? AND teacher_id = ?",
                    (subject_name, int(request.form['subject_id']), teacher_id),
                )
                conn.commit()
                flash('Subject updated successfully.', 'success')

            elif action == 'delete':
                subject_id = int(request.form['subject_id'])
                cursor.execute("DELETE FROM marks WHERE subject_id = ?", (subject_id,))
                cursor.execute("UPDATE exams SET subject_id = NULL WHERE teacher_id = ? AND subject_id = ?", (teacher_id, subject_id))
                cursor.execute("DELETE FROM subjects WHERE id = ? AND teacher_id = ?", (subject_id, teacher_id))
                conn.commit()
                flash('Subject deleted successfully.', 'success')
        except sqlite3.IntegrityError:
            flash('Subject already exists.', 'danger')

    cursor.execute(
        '''
        SELECT
            s.*,
            COUNT(DISTINCT st.id) AS student_count,
            COUNT(DISTINCT e.id) AS exam_count
        FROM subjects s
        LEFT JOIN students st ON st.teacher_id = s.teacher_id
        LEFT JOIN exams e ON e.teacher_id = s.teacher_id
        WHERE s.teacher_id = ?
        GROUP BY s.id
        ORDER BY s.name
        ''',
        (teacher_id,),
    )
    subjects_list = cursor.fetchall()
    conn.close()
    return render_template('teacher/subjects.html', subjects=subjects_list)


@main_bp.route('/attendance', methods=['GET', 'POST'])
@login_required(role='teacher')
def attendance():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    selected_month = request.values.get('month', type=int) or date.today().month
    selected_year = request.values.get('year', type=int) or date.today().year
    selected_month = min(max(selected_month, 1), 12)
    selected_year = min(max(selected_year, 1900), 2100)

    if request.method == 'POST':
        action = request.form.get('action', 'save_attendance')
        post_month = request.form.get('month', type=int) or selected_month
        post_year = request.form.get('year', type=int) or selected_year
        post_month = min(max(post_month, 1), 12)
        post_year = min(max(post_year, 1900), 2100)

        if action == 'add_holiday':
            holiday_date_raw = request.form.get('holiday_date', '').strip()
            holiday_name = request.form.get('holiday_name', '').strip()
            if not holiday_date_raw or not holiday_name:
                flash('Please provide a holiday date and name.', 'danger')
            else:
                try:
                    holiday_date = date.fromisoformat(holiday_date_raw)
                    cursor.execute(
                        '''
                        INSERT INTO holidays (teacher_id, holiday_date, holiday_name)
                        VALUES (?, ?, ?)
                        ON CONFLICT(teacher_id, holiday_date) DO UPDATE SET
                            holiday_name = excluded.holiday_name
                        ''',
                        (teacher_id, holiday_date.isoformat(), holiday_name),
                    )
                    conn.commit()
                    flash('Holiday saved successfully.', 'success')
                    conn.close()
                    return redirect(url_for('main.attendance', month=holiday_date.month, year=holiday_date.year))
                except ValueError:
                    flash('Please enter a valid holiday date.', 'danger')

        elif action == 'delete_holiday':
            holiday_id = int(request.form['holiday_id'])
            cursor.execute("DELETE FROM holidays WHERE id = ? AND teacher_id = ?", (holiday_id, teacher_id))
            conn.commit()
            flash('Holiday removed successfully.', 'success')
            conn.close()
            return redirect(url_for('main.attendance', month=post_month, year=post_year))

        elif action == 'reset_month':
            start_date, end_date = month_bounds(post_year, post_month)
            cursor.execute(
                '''
                DELETE FROM attendance
                WHERE teacher_id = ?
                  AND COALESCE(attendance_date, date) BETWEEN ? AND ?
                ''',
                (teacher_id, start_date.isoformat(), end_date.isoformat()),
            )
            conn.commit()
            flash('Attendance for the selected month has been cleared.', 'success')
            conn.close()
            return redirect(url_for('main.attendance', month=post_month, year=post_year))

        elif action == 'save_attendance':
            students_list = list(cursor.execute("SELECT * FROM students WHERE teacher_id = ? ORDER BY roll_no", (teacher_id,)))
            days = month_days(post_year, post_month)
            holiday_map, _ = fetch_month_holidays(cursor, teacher_id, post_year, post_month)
            start_date, end_date = month_bounds(post_year, post_month)

            cursor.execute(
                '''
                DELETE FROM attendance
                WHERE teacher_id = ?
                  AND COALESCE(attendance_date, date) BETWEEN ? AND ?
                ''',
                (teacher_id, start_date.isoformat(), end_date.isoformat()),
            )

            attendance_rows = []
            for student in students_list:
                for day in days:
                    if day['iso_date'] in holiday_map:
                        continue
                    status = normalize_status(request.form.get(f'status_{student["id"]}_{day["day"]}'), default='A')
                    if status == 'H':
                        status = 'A'
                    attendance_rows.append((teacher_id, student['id'], day['iso_date'], status, day['iso_date']))

            if attendance_rows:
                cursor.executemany(
                    '''
                    INSERT INTO attendance (teacher_id, student_id, date, status, attendance_date)
                    VALUES (?, ?, ?, ?, ?)
                    ''',
                    attendance_rows,
                )
            conn.commit()
            flash('Monthly attendance saved successfully.', 'success')
            conn.close()
            return redirect(url_for('main.attendance', month=post_month, year=post_year))

    register = build_month_register(cursor, teacher_id, selected_year, selected_month)
    today = date.today()
    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM attendance
        WHERE teacher_id = ?
          AND COALESCE(attendance_date, date) = ?
          AND status = 'P'
        ''',
        (teacher_id, today.isoformat()),
    )
    present_today = cursor.fetchone()['total'] if (selected_month == today.month and selected_year == today.year) else 0

    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM exams
        WHERE teacher_id = ? AND exam_date IS NOT NULL AND strftime('%Y-%m', exam_date) = ?
        ''',
        (teacher_id, f'{selected_year:04d}-{selected_month:02d}'),
    )
    month_exam_count = cursor.fetchone()['total']

    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM holidays
        WHERE teacher_id = ? AND strftime('%Y', holiday_date) = ? AND strftime('%m', holiday_date) = ?
        ''',
        (teacher_id, f'{selected_year:04d}', f'{selected_month:02d}'),
    )
    month_holiday_count = cursor.fetchone()['total']

    conn.close()
    return render_template(
        'teacher/attendance.html',
        register=register,
        month_options=MONTH_OPTIONS,
        selected_month=selected_month,
        selected_year=selected_year,
        current_month=today.month,
        current_year=today.year,
        present_today=present_today,
        month_exam_count=month_exam_count,
        month_holiday_count=month_holiday_count,
    )


@main_bp.route('/exams', methods=['GET', 'POST'])
@login_required(role='teacher')
def exams():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        action = request.form.get('action', 'create')

        if action == 'create':
            cursor.execute(
                '''
                INSERT INTO exams (teacher_id, name, max_marks, exam_date)
                VALUES (?, ?, ?, ?)
                ''',
                (
                    teacher_id,
                    request.form['name'].strip(),
                    float(request.form['max_marks']),
                    request.form.get('exam_date') or None,
                ),
            )
            conn.commit()
            flash('Exam created successfully.', 'success')

        elif action == 'edit':
            cursor.execute(
                '''
                UPDATE exams
                SET name = ?, max_marks = ?, exam_date = ?
                WHERE id = ? AND teacher_id = ?
                ''',
                (
                    request.form['name'].strip(),
                    float(request.form['max_marks']),
                    request.form.get('exam_date') or None,
                    int(request.form['exam_id']),
                    teacher_id,
                ),
            )
            conn.commit()
            flash('Exam updated successfully.', 'success')

        elif action == 'delete':
            exam_id = int(request.form['exam_id'])
            cursor.execute("DELETE FROM marks WHERE exam_id = ?", (exam_id,))
            cursor.execute("DELETE FROM exams WHERE id = ? AND teacher_id = ?", (exam_id, teacher_id))
            conn.commit()
            flash('Exam deleted successfully.', 'success')

    cursor.execute(
        '''
        SELECT *
        FROM exams
        WHERE teacher_id = ?
        ORDER BY COALESCE(exam_date, created_at) DESC
        ''',
        (teacher_id,),
    )
    exams_list = cursor.fetchall()

    cursor.execute("SELECT * FROM subjects WHERE teacher_id = ? ORDER BY name", (teacher_id,))
    subjects_list = cursor.fetchall()

    conn.close()
    return render_template('teacher/exams.html', exams=exams_list, subjects=subjects_list)


@main_bp.route('/exam/<int:exam_id>/marks', methods=['GET', 'POST'])
@login_required(role='teacher')
def enter_marks(exam_id):
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM exams WHERE id = ? AND teacher_id = ?", (exam_id, teacher_id))
    exam = cursor.fetchone()
    if not exam:
        conn.close()
        flash('Exam not found.', 'danger')
        return redirect(url_for('main.exams'))

    subjects, students_list, existing_marks = _build_mark_matrix(cursor, teacher_id, exam_id)

    if request.method == 'POST':
        if not subjects:
            conn.close()
            flash('Add at least one subject before entering marks.', 'danger')
            return redirect(url_for('main.subjects'))

        for student in students_list:
            for subject in subjects:
                field_name = f'mark_{student["id"]}_{subject["id"]}'
                raw_value = request.form.get(field_name, '').strip()
                if raw_value:
                    mark_value = float(raw_value)
                    if mark_value < 0 or mark_value > float(exam['max_marks']):
                        conn.close()
                        flash(
                            f'Marks for {student["name"]} in {subject["name"]} must be between 0 and {exam["max_marks"]}.',
                            'danger',
                        )
                        return redirect(url_for('main.enter_marks', exam_id=exam_id))

                    cursor.execute(
                        '''
                        INSERT INTO marks (exam_id, student_id, subject_id, marks_obtained)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(exam_id, student_id, subject_id) DO UPDATE SET
                            marks_obtained = excluded.marks_obtained
                        ''',
                        (exam_id, student['id'], subject['id'], mark_value),
                    )
                else:
                    cursor.execute(
                        '''
                        DELETE FROM marks
                        WHERE exam_id = ? AND student_id = ? AND subject_id = ?
                        ''',
                        (exam_id, student['id'], subject['id']),
                    )

        conn.commit()
        flash('All marks saved successfully.', 'success')
        return redirect(url_for('main.enter_marks', exam_id=exam_id))

    conn.close()
    return render_template(
        'teacher/enter_marks.html',
        exam=exam,
        students=students_list,
        subjects=subjects,
        existing_marks=existing_marks,
    )


@main_bp.route('/exam/<int:exam_id>/results')
@login_required(role='teacher')
def exam_results(exam_id):
    return redirect(url_for('main.results', exam_id=exam_id))


@main_bp.route('/results', methods=['GET'])
@login_required(role='teacher')
def results():
    teacher_id = session['user_id']
    exam_id = request.args.get('exam_id', type=int)
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        '''
        SELECT *
        FROM exams
        WHERE teacher_id = ?
        ORDER BY COALESCE(exam_date, created_at) DESC, created_at DESC
        ''',
        (teacher_id,),
    )
    exams_list = cursor.fetchall()

    selected_exam = None
    results = []
    subjects = []
    if exam_id:
        selected_exam, results = _build_exam_results(cursor, teacher_id, exam_id)
        if not selected_exam:
            conn.close()
            flash('Exam not found.', 'danger')
            return redirect(url_for('main.results'))
        subjects = _get_teacher_subjects(cursor, teacher_id)

    conn.close()
    return render_template(
        'teacher/results.html',
        exams=exams_list,
        selected_exam=selected_exam,
        subjects=subjects,
        results=results,
        selected_exam_id=exam_id,
    )


@main_bp.route('/fees', methods=['GET', 'POST'])
@login_required(role='teacher')
def fees():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'set_annual_all':
            annual_fee = float(request.form['annual_fee'])
            cursor.execute("SELECT id FROM students WHERE teacher_id = ?", (teacher_id,))
            students = cursor.fetchall()
            for student in students:
                cursor.execute(
                    '''
                    INSERT INTO fees (teacher_id, student_id, annual_fee, paid_amount)
                    VALUES (?, ?, ?, COALESCE((SELECT paid_amount FROM fees WHERE teacher_id = ? AND student_id = ?), 0))
                    ON CONFLICT(teacher_id, student_id) DO UPDATE SET
                        annual_fee = excluded.annual_fee,
                        updated_at = CURRENT_TIMESTAMP
                    ''',
                    (teacher_id, student['id'], annual_fee, teacher_id, student['id']),
                )
            conn.commit()
            flash('Annual fee assigned to all students successfully.', 'success')

        elif action == 'set_annual':
            student_id = int(request.form['student_id'])
            annual_fee = float(request.form['annual_fee'])
            cursor.execute(
                '''
                INSERT INTO fees (teacher_id, student_id, annual_fee, paid_amount)
                VALUES (?, ?, ?, COALESCE((SELECT paid_amount FROM fees WHERE teacher_id = ? AND student_id = ?), 0))
                ON CONFLICT(teacher_id, student_id) DO UPDATE SET
                    annual_fee = excluded.annual_fee,
                    updated_at = CURRENT_TIMESTAMP
                ''',
                (teacher_id, student_id, annual_fee, teacher_id, student_id),
            )
            conn.commit()
            flash('Annual fee updated successfully.', 'success')

        elif action == 'collect':
            fee_id = int(request.form['fee_id'])
            amount = float(request.form['amount'])
            cursor.execute("SELECT annual_fee, paid_amount FROM fees WHERE id = ? AND teacher_id = ?", (fee_id, teacher_id))
            fee_row = cursor.fetchone()
            if not fee_row:
                flash('Fee record not found.', 'danger')
            else:
                balance = max(float(fee_row['annual_fee']) - float(fee_row['paid_amount']), 0)
                if amount <= 0 or amount > balance:
                    flash('Collected amount must be greater than zero and not exceed the balance.', 'danger')
                else:
                    cursor.execute(
                        "UPDATE fees SET paid_amount = paid_amount + ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (amount, fee_id),
                    )
                    cursor.execute("INSERT INTO fee_transactions (fee_id, amount) VALUES (?, ?)", (fee_id, amount))
                    conn.commit()
                    flash('Fee collected successfully.', 'success')

    cursor.execute(
        '''
        SELECT
            s.id AS student_id,
            s.roll_no,
            s.name,
            COALESCE(f.id, 0) AS fee_id,
            COALESCE(f.annual_fee, 0) AS annual_fee,
            COALESCE(f.paid_amount, 0) AS paid_amount,
            COALESCE(f.annual_fee - f.paid_amount, 0) AS balance,
            CASE
                WHEN COALESCE(f.annual_fee, 0) = 0 THEN 'Pending'
                WHEN COALESCE(f.annual_fee - f.paid_amount, 0) = 0 THEN 'Paid'
                WHEN COALESCE(f.paid_amount, 0) > 0 THEN 'Partial'
                ELSE 'Pending'
            END AS status
        FROM students s
        LEFT JOIN fees f ON s.id = f.student_id AND f.teacher_id = s.teacher_id
        WHERE s.teacher_id = ?
        ORDER BY s.roll_no
        ''',
        (teacher_id,),
    )
    fees_list = cursor.fetchall()

    cursor.execute(
        '''
        SELECT annual_fee
        FROM fees
        WHERE teacher_id = ? AND annual_fee > 0
        ORDER BY updated_at DESC
        LIMIT 1
        ''',
        (teacher_id,),
    )
    default_fee_row = cursor.fetchone()
    default_annual_fee = float(default_fee_row['annual_fee']) if default_fee_row else 0

    conn.close()
    return render_template('teacher/fees.html', fees=fees_list, default_annual_fee=default_annual_fee)


@main_bp.route('/notes', methods=['GET', 'POST'])
@login_required(role='teacher')
def notes():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        action = request.form.get('action', 'add_file')

        if action == 'add_file':
            title = request.form['title'].strip()
            file = request.files['file']
            allowed = ('.pdf', '.docx', '.ppt', '.pptx')

            if file and file.filename.lower().endswith(allowed):
                try:
                    filepath = _save_upload(file, 'notes')
                    cursor.execute(
                        '''
                        INSERT INTO notes (teacher_id, title, filename, file_path, note_type, content, is_pinned, updated_at)
                        VALUES (?, ?, ?, ?, 'file', '', 0, CURRENT_TIMESTAMP)
                        ''',
                        (teacher_id, title, secure_filename(file.filename), filepath),
                    )
                    conn.commit()
                    flash('Note uploaded successfully.', 'success')
                except ValueError:
                    flash('Invalid file name.', 'danger')
            else:
                flash('Allowed file types: PDF, DOCX, PPT, PPTX.', 'danger')

        elif action == 'add_quick':
            title = request.form['title'].strip()
            content = request.form.get('content', '').strip()
            is_pinned = 1 if request.form.get('is_pinned') else 0
            if not title or not content:
                flash('Please enter both a title and note text.', 'danger')
            else:
                cursor.execute(
                    '''
                    INSERT INTO notes (teacher_id, title, filename, file_path, note_type, content, is_pinned, updated_at)
                    VALUES (?, ?, '', '', 'quick', ?, ?, CURRENT_TIMESTAMP)
                    ''',
                    (teacher_id, title, content, is_pinned),
                )
                conn.commit()
                flash('Quick note added successfully.', 'success')

        elif action == 'toggle_pin':
            note_id = int(request.form['note_id'])
            cursor.execute(
                '''
                UPDATE notes
                SET is_pinned = CASE WHEN is_pinned = 1 THEN 0 ELSE 1 END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND teacher_id = ?
                ''',
                (note_id, teacher_id),
            )
            conn.commit()
            flash('Note pin updated.', 'success')

        elif action == 'edit':
            note_id = int(request.form['note_id'])
            title = request.form['title'].strip()
            content = request.form.get('content', '').strip()
            cursor.execute(
                '''
                UPDATE notes
                SET title = ?, content = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND teacher_id = ?
                ''',
                (title, content, note_id, teacher_id),
            )
            conn.commit()
            flash('Note updated successfully.', 'success')

        elif action == 'delete':
            note_id = int(request.form['note_id'])
            cursor.execute("SELECT * FROM notes WHERE id = ? AND teacher_id = ?", (note_id, teacher_id))
            note = cursor.fetchone()
            if note and note['note_type'] == 'file' and note['file_path']:
                file_path = Path(current_app.root_path) / 'static' / note['file_path']
                if file_path.exists():
                    file_path.unlink()
            cursor.execute("DELETE FROM notes WHERE id = ? AND teacher_id = ?", (note_id, teacher_id))
            conn.commit()
            flash('Note deleted successfully.', 'success')

    cursor.execute(
        '''
        SELECT *
        FROM notes
        WHERE teacher_id = ?
        ORDER BY is_pinned DESC, COALESCE(updated_at, uploaded_at) DESC, uploaded_at DESC
        ''',
        (teacher_id,),
    )
    notes_list = cursor.fetchall()
    conn.close()
    return render_template('teacher/notes.html', notes=notes_list)


@main_bp.route('/papers', methods=['GET', 'POST'])
@login_required(role='teacher')
def papers():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        title = request.form['title'].strip()
        file = request.files['file']
        allowed = ('.pdf', '.docx')

        if file and file.filename.lower().endswith(allowed):
            try:
                filepath = _save_upload(file, 'papers')
                cursor.execute(
                    '''
                    INSERT INTO question_papers (teacher_id, title, filename, file_path)
                    VALUES (?, ?, ?, ?)
                    ''',
                    (teacher_id, title, secure_filename(file.filename), filepath),
                )
                conn.commit()
                flash('Question paper uploaded successfully.', 'success')
            except ValueError:
                flash('Invalid file name.', 'danger')
        else:
            flash('Allowed file types: PDF and DOCX.', 'danger')

    cursor.execute("SELECT * FROM question_papers WHERE teacher_id = ? ORDER BY uploaded_at DESC", (teacher_id,))
    papers_list = cursor.fetchall()
    conn.close()
    return render_template('teacher/papers.html', papers=papers_list)


@main_bp.route('/reports')
@login_required(role='teacher')
def reports():
    teacher_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        '''
        SELECT *
        FROM exams
        WHERE teacher_id = ?
        ORDER BY COALESCE(exam_date, created_at) DESC, created_at DESC
        ''',
        (teacher_id,),
    )
    exams_list = cursor.fetchall()
    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM students
        WHERE teacher_id = ?
        ''',
        (teacher_id,),
    )
    total_students = cursor.fetchone()['total']
    cursor.execute(
        '''
        SELECT COUNT(*) AS total
        FROM attendance
        WHERE teacher_id = ? AND COALESCE(attendance_date, date) = ?
        ''',
        (teacher_id, date.today().isoformat()),
    )
    attendance_today = cursor.fetchone()['total']
    conn.close()
    return render_template(
        'teacher/reports.html',
        exams=exams_list,
        current_month=date.today().month,
        current_year=date.today().year,
        total_students=total_students,
        attendance_today=attendance_today,
    )


@main_bp.route('/reports/attendance')
@login_required(role='teacher')
def report_attendance():
    month = request.args.get('month', type=int) or date.today().month
    year = request.args.get('year', type=int) or date.today().year
    return export_attendance(session['user_id'], month=month, year=year)


@main_bp.route('/reports/marks')
@login_required(role='teacher')
def report_exam_result():
    exam_id = request.args.get('exam_id', type=int)
    if not exam_id:
        flash('Select an exam first.', 'warning')
        return redirect(url_for('main.results'))
    try:
        return export_marks(session['user_id'], exam_id=exam_id)
    except ValueError as error:
        flash(str(error), 'danger')
        return redirect(url_for('main.results', exam_id=exam_id))


@main_bp.route('/reports/fees')
@login_required(role='teacher')
def report_fees():
    return export_fees(session['user_id'])


@main_bp.route('/reports/students')
@login_required(role='teacher')
def report_students():
    return export_student_report(session['user_id'])


@main_bp.route('/settings/backup')
@login_required(role='teacher')
def backup_database():
    db_path = Path(current_app.root_path) / 'database' / 'school.db'
    if not db_path.exists():
        flash('Database file not found.', 'danger')
        return redirect(url_for('main.profile'))
    return send_file(db_path, as_attachment=True, download_name='school_backup.db')
