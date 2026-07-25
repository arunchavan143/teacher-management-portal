import calendar
from datetime import date

import pandas as pd


ATTENDANCE_STATUS_ORDER = ('P', 'A', 'L')
ATTENDANCE_STATUS_LABELS = {
    'P': 'Present',
    'A': 'Absent',
    'L': 'Leave',
    'H': 'Holiday',
}

MONTH_OPTIONS = [
    {'value': month, 'label': calendar.month_name[month]}
    for month in range(1, 13)
]


def normalize_status(value, default='A'):
    if value is None:
        return default

    raw = str(value).strip()
    if not raw:
        return default

    lowered = raw.lower()
    aliases = {
        'p': 'P',
        'present': 'P',
        'a': 'A',
        'absent': 'A',
        'l': 'L',
        'leave': 'L',
        'h': 'H',
        'holiday': 'H',
    }
    if lowered in aliases:
        return aliases[lowered]

    upper = raw.upper()
    if upper in ATTENDANCE_STATUS_LABELS:
        return upper

    return default


def month_name(month):
    return calendar.month_name[month]


def month_days(year, month):
    total_days = calendar.monthrange(year, month)[1]
    return [
        {
            'day': day,
            'date': date(year, month, day),
            'iso_date': date(year, month, day).isoformat(),
            'weekday_short': calendar.day_abbr[date(year, month, day).weekday()],
            'weekday_long': calendar.day_name[date(year, month, day).weekday()],
        }
        for day in range(1, total_days + 1)
    ]


def month_bounds(year, month):
    total_days = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, total_days)


def fetch_teacher_students(cursor, teacher_id):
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


def fetch_month_holidays(cursor, teacher_id, year, month):
    cursor.execute(
        '''
        SELECT id, holiday_date, holiday_name
        FROM holidays
        WHERE teacher_id = ?
          AND strftime('%Y', holiday_date) = ?
          AND strftime('%m', holiday_date) = ?
        ORDER BY holiday_date
        ''',
        (teacher_id, f'{year:04d}', f'{month:02d}'),
    )
    holidays = []
    holiday_map = {}
    for row in cursor.fetchall():
        holiday_date = row['holiday_date']
        holiday_map[holiday_date] = row['holiday_name']
        parsed_date = date.fromisoformat(holiday_date)
        holidays.append(
            {
                'id': row['id'],
                'holiday_date': holiday_date,
                'holiday_name': row['holiday_name'],
                'day': parsed_date.day,
                'weekday_short': calendar.day_abbr[parsed_date.weekday()],
                'weekday_long': calendar.day_name[parsed_date.weekday()],
            }
        )
    return holiday_map, holidays


def fetch_month_attendance(cursor, teacher_id, year, month):
    cursor.execute(
        '''
        SELECT
            student_id,
            COALESCE(attendance_date, date) AS attendance_date,
            status
        FROM attendance
        WHERE teacher_id = ?
          AND strftime('%Y', COALESCE(attendance_date, date)) = ?
          AND strftime('%m', COALESCE(attendance_date, date)) = ?
        ''',
        (teacher_id, f'{year:04d}', f'{month:02d}'),
    )
    attendance_map = {}
    for row in cursor.fetchall():
        attendance_date = row['attendance_date']
        if not attendance_date:
            continue
        attendance_map[(row['student_id'], attendance_date)] = normalize_status(row['status'])
    return attendance_map


def build_month_register(cursor, teacher_id, year, month):
    students = fetch_teacher_students(cursor, teacher_id)
    days = month_days(year, month)
    holiday_map, holidays = fetch_month_holidays(cursor, teacher_id, year, month)
    attendance_map = fetch_month_attendance(cursor, teacher_id, year, month)

    working_days = max(len(days) - len(holidays), 0)
    student_rows = []
    attendance_percentages = []

    for student in students:
        day_statuses = []
        present_days = 0
        leave_days = 0

        for day in days:
            if day['iso_date'] in holiday_map:
                status = 'H'
            else:
                status = normalize_status(attendance_map.get((student['id'], day['iso_date'])), default='A')
                if status == 'P':
                    present_days += 1
                elif status == 'L':
                    leave_days += 1
            day_statuses.append(status)

        attendance_pct = round((present_days / working_days) * 100, 2) if working_days else 0
        attendance_percentages.append(attendance_pct)
        student_rows.append(
            {
                'id': student['id'],
                'roll_no': student['roll_no'],
                'name': student['name'],
                'day_statuses': day_statuses,
                'present_days': present_days,
                'working_days': working_days,
                'leave_days': leave_days,
                'attendance_pct': attendance_pct,
            }
        )

    summary = {
        'total_students': len(students),
        'working_days': working_days,
        'holiday_count': len(holidays),
        'average_attendance': round(sum(attendance_percentages) / len(attendance_percentages), 2) if attendance_percentages else 0,
        'highest_attendance': max(attendance_percentages) if attendance_percentages else 0,
        'lowest_attendance': min(attendance_percentages) if attendance_percentages else 0,
    }

    return {
        'year': year,
        'month': month,
        'month_name': month_name(month),
        'days': days,
        'students': student_rows,
        'holidays': holidays,
        'holiday_map': holiday_map,
        'summary': summary,
    }


def build_attendance_export_frame(cursor, teacher_id, year, month):
    register = build_month_register(cursor, teacher_id, year, month)
    rows = []

    for student in register['students']:
        row = {
            'Roll No': student['roll_no'],
            'Student Name': student['name'],
        }
        for day, status in zip(register['days'], student['day_statuses']):
            row[str(day['day'])] = status
        row['Present Days'] = student['present_days']
        row['Working Days'] = student['working_days']
        row['Attendance Percentage'] = student['attendance_pct']
        rows.append(row)

    columns = ['Roll No', 'Student Name'] + [str(day['day']) for day in register['days']] + ['Present Days', 'Working Days', 'Attendance Percentage']
    df = pd.DataFrame(rows, columns=columns)
    return register, df


def build_student_attendance_history(cursor, teacher_id, student_id):
    cursor.execute("SELECT * FROM students WHERE id = ? AND teacher_id = ?", (student_id, teacher_id))
    student = cursor.fetchone()
    if not student:
        return None, [], {'present_days': 0, 'working_days': 0, 'attendance_pct': 0}

    cursor.execute(
        '''
        SELECT
            strftime('%Y-%m', COALESCE(attendance_date, date)) AS month_key,
            COALESCE(attendance_date, date) AS attendance_date,
            status
        FROM attendance
        WHERE teacher_id = ?
          AND student_id = ?
        ''',
        (teacher_id, student_id),
    )
    attendance_by_month = {}
    for row in cursor.fetchall():
        month_key = row['month_key']
        attendance_by_month.setdefault(month_key, []).append(
            {
                'attendance_date': row['attendance_date'],
                'status': normalize_status(row['status']),
            }
        )

    cursor.execute(
        '''
        SELECT
            strftime('%Y-%m', holiday_date) AS month_key,
            holiday_date
        FROM holidays
        WHERE teacher_id = ?
        ORDER BY holiday_date
        ''',
        (teacher_id,),
    )
    holiday_dates = {}
    for row in cursor.fetchall():
        holiday_dates.setdefault(row['month_key'], set()).add(row['holiday_date'])

    month_keys = sorted(set(attendance_by_month) | set(holiday_dates), reverse=True)
    history = []
    total_present = 0
    total_working_days = 0

    for month_key in month_keys:
        year, month = map(int, month_key.split('-'))
        total_days = calendar.monthrange(year, month)[1]
        month_holidays = holiday_dates.get(month_key, set())
        working_days = max(total_days - len(month_holidays), 0)
        present_days = sum(
            1
            for row in attendance_by_month.get(month_key, [])
            if row['attendance_date'] not in month_holidays and row['status'] == 'P'
        )
        attendance_pct = round((present_days / working_days) * 100, 2) if working_days else 0

        total_present += present_days
        total_working_days += working_days

        history.append(
            {
                'month_key': month_key,
                'month_label': f'{month_name(month)} {year}',
                'present_days': present_days,
                'working_days': working_days,
                'holiday_count': len(month_holidays),
                'attendance_pct': attendance_pct,
            }
        )

    overall_pct = round((total_present / total_working_days) * 100, 2) if total_working_days else 0
    summary = {
        'present_days': total_present,
        'working_days': total_working_days,
        'attendance_pct': overall_pct,
    }
    return student, history, summary
