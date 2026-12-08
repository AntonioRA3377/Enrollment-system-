import os
import io
import re
import csv
import uuid
from datetime import datetime, timedelta

def compute_student_billing(cursor, student_id):
    cursor.execute("SELECT * FROM enrollments WHERE student_id = %s ORDER BY enrollment_id ASC", (student_id,))
    all_enrollments = cursor.fetchall()
    enrollment = all_enrollments[-1] if all_enrollments else None
    earliest_enr = all_enrollments[0] if all_enrollments else None

    cursor.execute("SHOW COLUMNS FROM courses")
    c_cols = {c['Field'] for c in cursor.fetchall()}
    title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'course_code')

    enrolled_courses = []
    if all_enrollments:
        try:
            cursor.execute(
                f"SELECT DISTINCT co.*, c.course_code, "
                f"COALESCE(c.`{title_col}`, c.course_code) AS course_title, "
                f"COALESCE(c.units, 3) AS units "
                f"FROM enrollments e "
                f"JOIN course_offerings co ON e.offering_id = co.offering_id "
                f"JOIN courses c ON co.course_id = c.course_id "
                f"WHERE e.student_id = %s ORDER BY c.course_code",
                (student_id,)
            )
            enrolled_courses = cursor.fetchall()
        except Exception:
            enrolled_courses = []

        if not enrolled_courses:
            try:
                cursor.execute(
                    f"SELECT DISTINCT co.*, c.course_code, "
                    f"COALESCE(c.`{title_col}`, c.course_code) AS course_title, "
                    f"COALESCE(c.units, 3) AS units "
                    f"FROM enrollment_items ei "
                    f"JOIN enrollments e ON ei.enrollment_id = e.enrollment_id "
                    f"JOIN course_offerings co ON ei.offering_id = co.offering_id "
                    f"JOIN courses c ON co.course_id = c.course_id "
                    f"WHERE e.student_id = %s ORDER BY c.course_code",
                    (student_id,)
                )
                enrolled_courses = cursor.fetchall()
            except Exception:
                enrolled_courses = []

    total_units = sum(int(item.get('units') or 3) for item in enrolled_courses)
    tuition_fee = total_units * 500
    miscellaneous_fee = 1500 if enrolled_courses else 0
    grand_total = float(tuition_fee + miscellaneous_fee)

    payments_history = []
    try:
        cursor.execute(
            "SELECT DISTINCT p.* FROM payments p "
            "JOIN enrollments e ON p.enrollment_id = e.enrollment_id "
            "WHERE e.student_id = %s ORDER BY p.payment_id DESC",
            (student_id,)
        )
        payments_history = cursor.fetchall()
    except Exception:
        payments_history = []

    total_paid = sum(float(p.get('amount') or 0) for p in payments_history)
    balance_due = max(0.0, grand_total - total_paid)

    due_date_str = None
    due_status = 'No Balance'
    is_overdue = False
    if earliest_enr and earliest_enr.get('enrollment_date'):
        ed = earliest_enr['enrollment_date']
        if isinstance(ed, str):
            try:
                ed_dt = datetime.strptime(ed[:19], '%Y-%m-%d %H:%M:%S')
            except Exception:
                ed_dt = datetime.now()
        else:
            ed_dt = ed
        due_dt = ed_dt + timedelta(days=15)
        due_date_str = due_dt.strftime('%Y-%m-%d')
        if grand_total > 0 and balance_due <= 0:
            due_status = 'Paid in Full'
        elif balance_due > 0:
            if datetime.now() > due_dt:
                due_status = 'Overdue'
                is_overdue = True
            elif (due_dt - datetime.now()).days <= 5:
                due_status = 'Due Soon'
            else:
                due_status = 'On Schedule'

    return {
        'enrollment': enrollment,
        'courses': enrolled_courses,
        'total_units': total_units,
        'tuition_fee': tuition_fee,
        'miscellaneous_fee': miscellaneous_fee,
        'grand_total': grand_total,
        'total_paid': total_paid,
        'balance_due': balance_due,
        'payments': payments_history,
        'due_date': due_date_str,
        'due_status': due_status,
        'is_overdue': is_overdue,
    }

from functools import wraps
import mysql.connector
from flask import Flask, render_template, request, redirect, url_for, flash, session, Response, send_file, abort
from werkzeug.security import generate_password_hash, check_password_hash
try:
    from xhtml2pdf import pisa
except ImportError:
    pisa = None

app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'enrollment_system_prod_secret_2026')

UPLOAD_FOLDER = os.path.join('static', 'uploads')
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

from dotenv import load_dotenv
load_dotenv()

import base64
from mysql.connector import pooling

app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 86400
_DB_POOL = None

def get_db_connection():
    global _DB_POOL
    if _DB_POOL is None:
        db_host = os.getenv('DB_HOST', '127.0.0.1')
        _DB_POOL = pooling.MySQLConnectionPool(
            pool_name="enrollsys_pool",
            pool_size=5,
            pool_reset_session=True,
            host=db_host,
            user=os.getenv('DB_USER', 'root'),
            password=os.getenv('DB_PASSWORD', 'admin1234'),
            database=os.getenv('DB_NAME', 'enrollment_system_db'),
            port=int(os.getenv('DB_PORT', 3306)),
            ssl_disabled=db_host in ('127.0.0.1', 'localhost')
        )
    return _DB_POOL.get_connection()

def encode_uploaded_photo(file_storage):
    if not file_storage or not file_storage.filename or not allowed_file(file_storage.filename):
        return None
    ext = file_storage.filename.rsplit('.', 1)[1].lower()
    mime = 'image/jpeg' if ext in ('jpg', 'jpeg') else f'image/{ext}'
    raw = file_storage.read()
    if not raw:
        return None
    return f"data:{mime};base64," + base64.b64encode(raw).decode('ascii')


try:
    _c = get_db_connection()
    _cur = _c.cursor()
    _cur.execute("ALTER TABLE students MODIFY COLUMN profile_image MEDIUMTEXT")
    _c.commit()
    _cur.close()
    _c.close()
except Exception:
    pass

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in to access this page.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

@app.route('/')
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM users WHERE username = %s", (username,))
        user = cursor.fetchone()
        cursor.close()
        conn.close()

        if user and check_password_hash(user['password_hash'], password):
            session['user_id'] = user['user_id']
            session['username'] = user['username']
            session['role'] = user.get('role', 'admin')
            flash('Logged in successfully!', 'success')
            return redirect(url_for('students'))
        else:
            flash('Invalid username or password.', 'danger')

    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    flash('Logged out successfully.', 'info')
    return redirect(url_for('login'))



@app.route('/students')
@login_required
def students():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    query = request.args.get('q', '').strip()
    program_id = request.args.get('program_id', '').strip()
    page = request.args.get('page', 1, type=int)
    per_page = 5
    offset = (page - 1) * per_page

    where_clauses = []
    params = []

    if query:
        where_clauses.append("(s.first_name LIKE %s OR s.last_name LIKE %s OR CONCAT(s.first_name, ' ', s.last_name) LIKE %s OR s.student_number LIKE %s OR s.email LIKE %s)")
        search_term = f"%{query}%"
        params.extend([search_term, search_term, search_term, search_term, search_term])

    if program_id:
        where_clauses.append("s.program_id = %s")
        params.append(program_id)

    where_sql = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""

    count_sql = f"SELECT COUNT(*) AS total FROM students s{where_sql}"
    cursor.execute(count_sql, tuple(params))
    total_count = cursor.fetchone()['total']

    data_sql = f"""
        SELECT s.*, p.program_name, p.program_code 
        FROM students s 
        LEFT JOIN programs p ON s.program_id = p.program_id
        {where_sql}
        ORDER BY s.student_id DESC
        LIMIT %s OFFSET %s
    """
    params.extend([per_page, offset])
    cursor.execute(data_sql, tuple(params))
    students_list = cursor.fetchall()

    cursor.execute("SELECT * FROM programs")
    programs = cursor.fetchall()

    cursor.close()
    conn.close()

    total_pages = (total_count + per_page - 1) // per_page if total_count > 0 else 1

    return render_template(
        'students.html',
        students=students_list,
        programs=programs,
        query=query,
        selected_program=program_id,
        page=page,
        total_pages=total_pages,
        total_count=total_count
    )

@app.route('/student/new', methods=['GET', 'POST'])
@login_required
def student_new():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    if request.method == 'POST':
        student_number = request.form['student_number']
        first_name = request.form['first_name']
        last_name = request.form['last_name']
        email = request.form['email']
        program_id = request.form.get('program_id') or None

        profile_image = 'default_avatar.png'
        file = request.files.get('profile_image')
        encoded_photo = encode_uploaded_photo(file)
        if encoded_photo:
            profile_image = encoded_photo

        cursor.execute(
            "INSERT INTO students (student_number, first_name, last_name, email, program_id, profile_image) VALUES (%s, %s, %s, %s, %s, %s)",
            (student_number, first_name, last_name, email, program_id, profile_image)
        )
        conn.commit()
        cursor.close()
        conn.close()

        flash('Student added successfully!', 'success')
        return redirect(url_for('students'))

    cursor.execute("SELECT * FROM programs")
    programs = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template('student_form.html', programs=programs)


@app.route('/student/<int:student_id>/unenroll', methods=['POST'])
@login_required
def student_unenroll(student_id):
    if session.get('role') != 'admin':
        flash('Only administrators can unenroll and erase student records.', 'danger')
        return redirect(url_for('dashboard'))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        student = cursor.fetchone()
        if not student:
            flash('Student record not found.', 'danger')
            return redirect(url_for('students'))

        full_name = f"{student.get('first_name', '')} {student.get('last_name', '')}".strip()
        student_num = student.get('student_number', '')
        profile_img = student.get('profile_image')

        cursor.execute("SHOW TABLES")
        existing_tables = {list(r.values())[0] for r in cursor.fetchall()}

        def table_has_col(tbl, col):
            if tbl not in existing_tables:
                return False
            cursor.execute(f"SHOW COLUMNS FROM `{tbl}` LIKE %s", (col,))
            return cursor.fetchone() is not None

        cursor.execute("SELECT enrollment_id FROM enrollments WHERE student_id = %s", (student_id,))
        enrollment_ids = [r['enrollment_id'] for r in cursor.fetchall()]

        if enrollment_ids:
            placeholders = ", ".join(["%s"] * len(enrollment_ids))
            if table_has_col('payments', 'enrollment_id'):
                cursor.execute(f"DELETE FROM payments WHERE enrollment_id IN ({placeholders})", enrollment_ids)
            if table_has_col('fees', 'enrollment_id'):
                cursor.execute(f"DELETE FROM fees WHERE enrollment_id IN ({placeholders})", enrollment_ids)
            if table_has_col('assessments', 'enrollment_id'):
                cursor.execute(f"DELETE FROM assessments WHERE enrollment_id IN ({placeholders})", enrollment_ids)
            if table_has_col('enrollment_items', 'enrollment_id'):
                cursor.execute(f"DELETE FROM enrollment_items WHERE enrollment_id IN ({placeholders})", enrollment_ids)

        for tbl in ('payments', 'fees', 'assessments', 'enrollments', 'users'):
            if table_has_col(tbl, 'student_id'):
                cursor.execute(f"DELETE FROM `{tbl}` WHERE student_id = %s", (student_id,))

        cursor.execute("DELETE FROM students WHERE student_id = %s", (student_id,))

        if 'audit_logs' in existing_tables:
            try:
                cursor.execute(
                    "INSERT INTO audit_logs (action, details) VALUES (%s, %s)",
                    ('UNENROLL_STUDENT', f"Permanently unenrolled and erased {full_name} ({student_num})")
                )
            except Exception:
                pass

        conn.commit()

        if profile_img and profile_img != 'default_avatar.png':
            img_path = os.path.join(app.config.get('UPLOAD_FOLDER', 'static/uploads'), profile_img)
            if os.path.exists(img_path):
                try:
                    os.remove(img_path)
                except OSError:
                    pass

        flash(f"Student {full_name} ({student_num}) has been unenrolled and all records were permanently erased.", 'success')
    except Exception as e:
        conn.rollback()
        flash(f"Failed to unenroll student: {str(e)}", 'danger')
    finally:
        cursor.close()
        conn.close()

    return redirect(url_for('students'))

@app.route('/student/<int:student_id>')
@login_required
def student_profile(student_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    try:
        cursor.execute(
            "SELECT s.*, p.program_code, p.program_name FROM students s "
            "LEFT JOIN programs p ON s.program_id = p.program_id WHERE s.student_id = %s",
            (student_id,)
        )
        student = cursor.fetchone()
    except Exception:
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        student = cursor.fetchone()

    if not student:
        cursor.close()
        conn.close()
        flash('Student not found.', 'danger')
        return redirect(url_for('students'))

    cursor.execute("SHOW COLUMNS FROM courses")
    c_cols = {c['Field'] for c in cursor.fetchall()}
    title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'course_code')

    enrolled_courses = []
    try:
        cursor.execute(
            f"SELECT e.*, c.course_code, COALESCE(c.`{title_col}`, c.course_code) AS course_name, COALESCE(c.units, 3) AS units "
            "FROM enrollments e "
            "JOIN course_offerings co ON e.offering_id = co.offering_id "
            "JOIN courses c ON co.course_id = c.course_id "
            "WHERE e.student_id = %s",
            (student_id,)
        )
        enrolled_courses = cursor.fetchall()
    except Exception:
        enrolled_courses = []

    if not enrolled_courses:
        try:
            cursor.execute(
                f"SELECT e.*, c.course_code, COALESCE(c.`{title_col}`, c.course_code) AS course_name, COALESCE(c.units, 3) AS units "
                "FROM enrollment_items ei "
                "JOIN enrollments e ON ei.enrollment_id = e.enrollment_id "
                "JOIN course_offerings co ON ei.offering_id = co.offering_id "
                "JOIN courses c ON co.course_id = c.course_id "
                "WHERE e.student_id = %s",
                (student_id,)
            )
            enrolled_courses = cursor.fetchall()
        except Exception:
            pass

    cursor.close()
    conn.close()

    return render_template(
        'student_profile.html',
        student=student,
        enrolled_courses=enrolled_courses,
        enrollments=enrolled_courses
    )




# ----------------------------------------------------
# Dashboards & Statement of Account (Labs 24-25 & SOA)
# ----------------------------------------------------

@app.route('/dashboard')
@login_required
def dashboard():
    role = session.get('role', 'admin')
    if role == 'student':
        return redirect(url_for('student_dashboard'))
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/dashboard')
@login_required
def admin_dashboard():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT COUNT(*) AS total FROM students")
    total_students = cursor.fetchone()['total']

    cursor.execute("SELECT COUNT(*) AS total FROM courses")
    total_courses = cursor.fetchone()['total']

    cursor.execute("SELECT COUNT(*) AS total FROM course_offerings")
    total_offerings = cursor.fetchone()['total']

    cursor.execute("SELECT COUNT(*) AS total FROM enrollments")
    total_enrollments = cursor.fetchone()['total']

    total_collected = 0.0
    recent_payments = []
    try:
        cursor.execute("SELECT COALESCE(SUM(amount), 0) AS total FROM payments")
        total_collected = float(cursor.fetchone()['total'] or 0)
        cursor.execute(
            "SELECT p.*, s.student_id, s.student_number, s.first_name, s.last_name "
            "FROM payments p "
            "JOIN enrollments e ON p.enrollment_id = e.enrollment_id "
            "JOIN students s ON e.student_id = s.student_id "
            "ORDER BY p.payment_id DESC LIMIT 8"
        )
        recent_payments = cursor.fetchall()
    except Exception:
        total_collected = 0.0
        recent_payments = []

    cursor.close()
    conn.close()

    return render_template(
        'admin_dashboard.html',
        total_students=total_students,
        total_courses=total_courses,
        total_offerings=total_offerings,
        total_enrollments=total_enrollments,
        total_collected=total_collected,
        recent_payments=recent_payments
    )

@app.route('/student/dashboard')
@login_required
def student_dashboard():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    user_id = session.get('user_id')
    student_id = session.get('student_id')

    if not student_id and user_id:
        cursor.execute("SELECT student_id FROM users WHERE user_id = %s", (user_id,))
        u = cursor.fetchone()
        if u and u.get('student_id'):
            student_id = u['student_id']

    student = None
    enrolled_courses = []

    if student_id:
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        student = cursor.fetchone()

        cursor.execute("SHOW COLUMNS FROM courses")
        c_cols = [c['Field'] for c in cursor.fetchall()]
        title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'title')

        cursor.execute(f"""
            SELECT e.enrollment_id, c.course_code, c.{title_col} AS course_title,
                   e.enrollment_date
            FROM enrollments e
            JOIN course_offerings co ON e.offering_id = co.offering_id
            JOIN courses c ON co.course_id = c.course_id
            WHERE e.student_id = %s
        """, (student_id,))
        enrolled_courses = cursor.fetchall()
    else:
        cursor.execute("SELECT * FROM students LIMIT 1")
        student = cursor.fetchone()
        if student:
            student_id = student['student_id']
            cursor.execute("SHOW COLUMNS FROM courses")
            c_cols = [c['Field'] for c in cursor.fetchall()]
            title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'title')

            cursor.execute(f"""
                SELECT e.enrollment_id, c.course_code, c.{title_col} AS course_title,
                       e.enrollment_date
                FROM enrollments e
                JOIN course_offerings co ON e.offering_id = co.offering_id
                JOIN courses c ON co.course_id = c.course_id
                WHERE e.student_id = %s
            """, (student_id,))
            enrolled_courses = cursor.fetchall()

    billing = compute_student_billing(cursor, student['student_id']) if student else None
    cursor.close()
    conn.close()

    return render_template(
        'student_dashboard.html',
        student=student,
        enrolled_courses=enrolled_courses,
        billing=billing
    )



@app.route('/student/<int:student_id>/soa')
@app.route('/statement_of_account/<int:student_id>')
@login_required
def statement_of_account(student_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    try:
        cursor.execute(
            "SELECT s.*, p.program_name, p.program_code "
            "FROM students s "
            "LEFT JOIN programs p ON s.program_id = p.program_id "
            "WHERE s.student_id = %s",
            (student_id,)
        )
        student = cursor.fetchone()
    except Exception:
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        student = cursor.fetchone()

    if not student:
        cursor.close()
        conn.close()
        flash('Student record not found.', 'danger')
        return redirect(url_for('students'))

    billing = compute_student_billing(cursor, student_id)
    cursor.close()
    conn.close()

    return render_template(
        'statement_of_account.html',
        student=student,
        enrollment=billing['enrollment'],
        courses=billing['courses'],
        total_units=billing['total_units'],
        tuition_fee=billing['tuition_fee'],
        miscellaneous_fee=billing['miscellaneous_fee'],
        grand_total=billing['grand_total'],
        total_paid=billing['total_paid'],
        balance_due=billing['balance_due'],
        payments=billing['payments'],
        due_date=billing['due_date'],
        due_status=billing['due_status'],
        is_overdue=billing['is_overdue']
    )


@app.route('/student/<int:student_id>/pay', methods=['POST'], endpoint='student_pay_fees')
@login_required
def student_pay_fees(student_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        student = cursor.fetchone()
        if not student:
            flash('Student record not found.', 'danger')
            return redirect(url_for('students'))

        billing = compute_student_billing(cursor, student_id)
        if not billing['enrollment']:
            flash('No active enrollment found to apply payment.', 'warning')
            return redirect(url_for('statement_of_account', student_id=student_id))

        try:
            amount = round(float(request.form.get('amount', 0)), 2)
        except ValueError:
            amount = 0.0

        method = request.form.get('payment_method', 'Online Payment').strip() or 'Online Payment'
        ref_no = request.form.get('reference_no', '').strip() or f"PAY-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        if amount <= 0:
            flash('Please enter a valid payment amount greater than ₱0.00.', 'warning')
            return redirect(url_for('statement_of_account', student_id=student_id))

        if billing['balance_due'] > 0 and amount > billing['balance_due']:
            amount = billing['balance_due']

        cursor.execute("SHOW COLUMNS FROM payments")
        p_cols = {c['Field'] for c in cursor.fetchall()}
        for col_name, col_def in [
            ('payment_method', "VARCHAR(50) DEFAULT 'Online Payment'"),
            ('reference_no', "VARCHAR(100) NULL")
        ]:
            if col_name not in p_cols:
                try:
                    cursor.execute(f"ALTER TABLE payments ADD COLUMN `{col_name}` {col_def}")
                    conn.commit()
                    p_cols.add(col_name)
                except Exception:
                    pass

        cols = ['enrollment_id', 'amount']
        vals = [billing['enrollment']['enrollment_id'], amount]
        if 'student_id' in p_cols:
            cols.append('student_id')
            vals.append(student_id)
        if 'payment_date' in p_cols:
            cols.append('payment_date')
            vals.append(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        if 'payment_method' in p_cols:
            cols.append('payment_method')
            vals.append(method)
        if 'reference_no' in p_cols:
            cols.append('reference_no')
            vals.append(ref_no)

        col_sql = ", ".join(f"`{c}`" for c in cols)
        ph_sql = ", ".join(["%s"] * len(vals))
        cursor.execute(f"INSERT INTO payments ({col_sql}) VALUES ({ph_sql})", vals)
        conn.commit()

        flash(f"Payment of ₱{amount:,.2f} via {method} recorded successfully!", 'success')
    except Exception as e:
        conn.rollback()
        flash(f'Payment failed: {str(e)}', 'danger')
    finally:
        cursor.close()
        conn.close()

    return redirect(url_for('statement_of_account', student_id=student_id))




@app.route('/courses', endpoint='courses')
@login_required
def courses():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM courses")
    courses_list = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template('courses.html', courses=courses_list)




@app.route('/course_offerings', endpoint='course_offerings')
@app.route('/offerings', endpoint='offerings')
@login_required
def course_offerings():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SHOW COLUMNS FROM courses")
        c_cols = {c['Field'] for c in cursor.fetchall()}
        title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'course_code')

        cursor.execute("SHOW COLUMNS FROM course_offerings")
        co_cols = {c['Field'] for c in cursor.fetchall()}
        sec_col = 'section_name' if 'section_name' in co_cols else ('section' if 'section' in co_cols else None)
        sec_expr = f"co.`{sec_col}`" if sec_col else "'Sec A'"
        sched_expr = "co.schedule" if 'schedule' in co_cols else "'TBA'"
        room_expr = "co.room" if 'room' in co_cols else "'TBA'"
        cap_expr = "COALESCE(co.capacity, 40)" if 'capacity' in co_cols else "40"
        sem_expr = "co.semester" if 'semester' in co_cols else "'1st Sem'"
        ay_expr = "co.academic_year" if 'academic_year' in co_cols else "'2025-2026'"

        cursor.execute(f"""
            SELECT co.offering_id, co.course_id, c.course_code,
                   COALESCE(c.`{title_col}`, c.course_code) AS course_title,
                   COALESCE(c.`{title_col}`, c.course_code) AS course_name,
                   {sec_expr} AS section_name,
                   {sched_expr} AS schedule,
                   {room_expr} AS room,
                   {cap_expr} AS capacity,
                   {sem_expr} AS semester,
                   {ay_expr} AS academic_year,
                   (SELECT COUNT(*) FROM enrollments e WHERE e.offering_id = co.offering_id) AS enrolled_count
            FROM course_offerings co
            JOIN courses c ON co.course_id = c.course_id
            ORDER BY c.course_code, co.offering_id
        """)
        offerings_list = cursor.fetchall()
    except Exception as e:
        flash(f'Error loading offerings: {str(e)}', 'danger')
        offerings_list = []
    finally:
        cursor.close()
        conn.close()
    return render_template('course_offerings.html', offerings=offerings_list)


@app.route('/offerings/new', methods=['GET', 'POST'], endpoint='offering_new')
@app.route('/course_offerings/new', methods=['GET', 'POST'])
@login_required
def offering_new():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    # Ensure schedule/room/capacity/semester/academic_year columns exist on course_offerings
    cursor.execute("SHOW COLUMNS FROM course_offerings")
    co_cols = {c['Field'] for c in cursor.fetchall()}
    for col_name, col_def in [
        ('section_name', "VARCHAR(50) DEFAULT 'Sec A'"),
        ('schedule', "VARCHAR(100) DEFAULT 'TBA'"),
        ('room', "VARCHAR(50) DEFAULT 'TBA'"),
        ('capacity', "INT DEFAULT 40"),
        ('semester', "VARCHAR(30) DEFAULT '1st Sem'"),
        ('academic_year', "VARCHAR(30) DEFAULT '2025-2026'")
    ]:
        if col_name not in co_cols and not (col_name == 'section_name' and 'section' in co_cols):
            try:
                cursor.execute(f"ALTER TABLE course_offerings ADD COLUMN `{col_name}` {col_def}")
                conn.commit()
                co_cols.add(col_name)
            except Exception:
                pass

    if request.method == 'POST':
        course_id = request.form.get('course_id')
        section_val = request.form.get('section_name', '').strip() or 'Sec A'
        schedule_val = request.form.get('schedule', '').strip() or 'TBA'
        room_val = request.form.get('room', '').strip() or 'TBA'
        capacity_val = request.form.get('capacity', 40) or 40
        semester_val = request.form.get('semester', '').strip() or '1st Sem'
        ay_val = request.form.get('academic_year', '').strip() or '2025-2026'

        try:
            cols = ['course_id']
            vals = [course_id]
            if 'section_name' in co_cols:
                cols.append('section_name')
                vals.append(section_val)
            elif 'section' in co_cols:
                cols.append('section')
                vals.append(section_val)
            if 'schedule' in co_cols:
                cols.append('schedule')
                vals.append(schedule_val)
            if 'room' in co_cols:
                cols.append('room')
                vals.append(room_val)
            if 'capacity' in co_cols:
                cols.append('capacity')
                vals.append(capacity_val)
            if 'semester' in co_cols:
                cols.append('semester')
                vals.append(semester_val)
            if 'academic_year' in co_cols:
                cols.append('academic_year')
                vals.append(ay_val)

            col_sql = ", ".join(f"`{c}`" for c in cols)
            ph_sql = ", ".join(["%s"] * len(vals))
            cursor.execute(f"INSERT INTO course_offerings ({col_sql}) VALUES ({ph_sql})", vals)
            conn.commit()
            flash('Course offering and schedule added successfully!', 'success')
            cursor.close()
            conn.close()
            return redirect(url_for('course_offerings'))
        except Exception as e:
            conn.rollback()
            flash(f'Error adding course offering: {str(e)}', 'danger')

    cursor.execute("SHOW COLUMNS FROM courses")
    c_cols = {c['Field'] for c in cursor.fetchall()}
    title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'course_code')
    cursor.execute(f"SELECT course_id, course_code, COALESCE(`{title_col}`, course_code) AS course_title FROM courses ORDER BY course_code")
    courses_list = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template('offering_form.html', courses=courses_list, offering=None)


@app.route('/offerings/<int:offering_id>/edit', methods=['GET', 'POST'], endpoint='offering_edit')
@login_required
def offering_edit(offering_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SHOW COLUMNS FROM course_offerings")
    co_cols = {c['Field'] for c in cursor.fetchall()}

    if request.method == 'POST':
        course_id = request.form.get('course_id')
        section_val = request.form.get('section_name', '').strip() or 'Sec A'
        schedule_val = request.form.get('schedule', '').strip() or 'TBA'
        room_val = request.form.get('room', '').strip() or 'TBA'
        capacity_val = request.form.get('capacity', 40) or 40
        semester_val = request.form.get('semester', '').strip() or '1st Sem'
        ay_val = request.form.get('academic_year', '').strip() or '2025-2026'

        try:
            updates = ["`course_id` = %s"]
            vals = [course_id]
            if 'section_name' in co_cols:
                updates.append("`section_name` = %s")
                vals.append(section_val)
            elif 'section' in co_cols:
                updates.append("`section` = %s")
                vals.append(section_val)
            if 'schedule' in co_cols:
                updates.append("`schedule` = %s")
                vals.append(schedule_val)
            if 'room' in co_cols:
                updates.append("`room` = %s")
                vals.append(room_val)
            if 'capacity' in co_cols:
                updates.append("`capacity` = %s")
                vals.append(capacity_val)
            if 'semester' in co_cols:
                updates.append("`semester` = %s")
                vals.append(semester_val)
            if 'academic_year' in co_cols:
                updates.append("`academic_year` = %s")
                vals.append(ay_val)

            vals.append(offering_id)
            cursor.execute(f"UPDATE course_offerings SET {', '.join(updates)} WHERE offering_id = %s", vals)
            conn.commit()
            flash('Course offering updated successfully!', 'success')
            cursor.close()
            conn.close()
            return redirect(url_for('course_offerings'))
        except Exception as e:
            conn.rollback()
            flash(f'Error updating course offering: {str(e)}', 'danger')

    cursor.execute("SELECT * FROM course_offerings WHERE offering_id = %s", (offering_id,))
    offering = cursor.fetchone()
    if not offering:
        cursor.close()
        conn.close()
        flash('Course offering not found.', 'danger')
        return redirect(url_for('course_offerings'))

    cursor.execute("SHOW COLUMNS FROM courses")
    c_cols = {c['Field'] for c in cursor.fetchall()}
    title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'course_code')
    cursor.execute(f"SELECT course_id, course_code, COALESCE(`{title_col}`, course_code) AS course_title FROM courses ORDER BY course_code")
    courses_list = cursor.fetchall()
    cursor.close()
    conn.close()
    return render_template('offering_form.html', courses=courses_list, offering=offering)


@app.route('/offerings/<int:offering_id>/delete', methods=['POST'], endpoint='offering_delete')
@login_required
def offering_delete(offering_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM course_offerings WHERE offering_id = %s", (offering_id,))
        conn.commit()
        flash('Course offering deleted successfully!', 'success')
    except Exception as e:
        conn.rollback()
        flash(f'Cannot delete offering (it may have active student enrollments): {str(e)}', 'danger')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('course_offerings'))




@app.route('/export_students_csv', endpoint='export_students_csv')
@app.route('/students/export_csv')
@login_required
def export_students_csv():
    import csv
    import io
    from flask import Response

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM students")
    students_data = cursor.fetchall()
    cursor.close()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)

    if students_data:
        writer.writerow(list(students_data[0].keys()))
        for row in students_data:
            writer.writerow(list(row.values()))
    else:
        writer.writerow(["student_id", "first_name", "last_name", "email", "program_id"])

    response = Response(output.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = "attachment; filename=students_report.csv"
    return response




@app.route('/import_students_csv', methods=['POST'], endpoint='import_students_csv')
@app.route('/students/import_csv', methods=['POST'])
@login_required
def import_students_csv():
    import csv
    import io

    # Check for file in request
    uploaded_file = None
    for key in request.files:
        if request.files[key].filename != '':
            uploaded_file = request.files[key]
            break

    if not uploaded_file:
        flash('No CSV file selected for import.', 'warning')
        return redirect(url_for('students'))

    try:
        stream = io.StringIO(uploaded_file.stream.read().decode("UTF-8"), newline=None)
        csv_reader = csv.DictReader(stream)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        count = 0
        
        for row in csv_reader:
            first_name = row.get('first_name') or row.get('First Name') or row.get('firstname') or ''
            last_name = row.get('last_name') or row.get('Last Name') or row.get('lastname') or ''
            email = row.get('email') or row.get('Email') or ''
            program_id = row.get('program_id') or row.get('Program ID') or None
            
            first_name = first_name.strip()
            last_name = last_name.strip()
            email = email.strip()

            if first_name and last_name:
                try:
                    cursor.execute("""
                        INSERT INTO students (first_name, last_name, email, program_id)
                        VALUES (%s, %s, %s, %s)
                    """, (first_name, last_name, email, program_id if program_id else None))
                    count += 1
                except Exception as err:
                    print("Row import skipped/error:", err)

        conn.commit()
        cursor.close()
        conn.close()
        flash(f'Successfully imported {count} student records from CSV!', 'success')
    except Exception as e:
        flash(f'Error processing CSV file: {str(e)}', 'danger')

    return redirect(url_for('students'))





@app.route('/courses/new', methods=['GET', 'POST'], endpoint='course_new')
@app.route('/courses/add', methods=['GET', 'POST'])
@login_required
def course_new():
    if request.method == 'POST':
        code = request.form.get('course_code')
        title = request.form.get('course_title')
        units = request.form.get('units', 3)
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("INSERT INTO courses (course_code, course_title, units) VALUES (%s, %s, %s)", (code, title, units))
            conn.commit()
            flash('Course added successfully!', 'success')
        except Exception as e:
            flash(f'Error adding course: {str(e)}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('courses'))
    return render_template('course_form.html')




@app.route('/student/<int:student_id>/enrollment', methods=['GET', 'POST'], endpoint='student_enrollment')
@app.route('/enrollment/<int:student_id>', methods=['GET', 'POST'], endpoint='enroll')
@login_required
def student_enrollment_action(student_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
    student = cursor.fetchone()
    if not student:
        cursor.close()
        conn.close()
        flash('Student record not found.', 'danger')
        return redirect(url_for('students'))

    cursor.execute("SHOW COLUMNS FROM course_offerings")
    co_cols = {c['Field'] for c in cursor.fetchall()}
    sec_col = 'section_name' if 'section_name' in co_cols else ('section' if 'section' in co_cols else None)
    cap_col = 'capacity' if 'capacity' in co_cols else ('max_students' if 'max_students' in co_cols else None)
    sched_col = 'schedule' if 'schedule' in co_cols else None
    room_col = 'room' if 'room' in co_cols else None

    cursor.execute("SHOW COLUMNS FROM courses")
    c_cols = {c['Field'] for c in cursor.fetchall()}
    title_col = 'course_title' if 'course_title' in c_cols else ('course_name' if 'course_name' in c_cols else 'course_code')

    if request.method == 'POST':
        offering_ids = request.form.getlist('offering_ids')
        if not offering_ids:
            cursor.close()
            conn.close()
            flash('Please select at least one course offering to enroll.', 'warning')
            return redirect(url_for('enroll', student_id=student_id))

        try:
            cursor.execute("SHOW TABLES")
            existing_tables = {list(r.values())[0] for r in cursor.fetchall()}

            cursor.execute("SHOW COLUMNS FROM enrollments")
            enr_cols = {c['Field'] for c in cursor.fetchall()}

            already_enrolled = set()
            if 'offering_id' in enr_cols:
                cursor.execute("SELECT offering_id FROM enrollments WHERE student_id = %s", (student_id,))
                already_enrolled = {str(r['offering_id']) for r in cursor.fetchall() if r.get('offering_id')}
            if 'enrollment_items' in existing_tables:
                cursor.execute("SELECT ei.offering_id FROM enrollment_items ei JOIN enrollments e ON ei.enrollment_id = e.enrollment_id WHERE e.student_id = %s", (student_id,))
                already_enrolled.update(str(r['offering_id']) for r in cursor.fetchall() if r.get('offering_id'))

            added_count = 0
            for oid in offering_ids:
                if str(oid) in already_enrolled:
                    continue

                if 'offering_id' in enr_cols:
                    if 'status' in enr_cols and 'enrollment_date' in enr_cols:
                        cursor.execute("INSERT INTO enrollments (student_id, offering_id, enrollment_date, status) VALUES (%s, %s, NOW(), 'Enrolled')", (student_id, oid))
                    elif 'enrollment_date' in enr_cols:
                        cursor.execute("INSERT INTO enrollments (student_id, offering_id, enrollment_date) VALUES (%s, %s, NOW())", (student_id, oid))
                    else:
                        cursor.execute("INSERT INTO enrollments (student_id, offering_id) VALUES (%s, %s)", (student_id, oid))
                    new_enr_id = cursor.lastrowid
                else:
                    cursor.execute("INSERT INTO enrollments (student_id, enrollment_date) VALUES (%s, NOW())", (student_id,))
                    new_enr_id = cursor.lastrowid

                if 'enrollment_items' in existing_tables and new_enr_id:
                    try:
                        cursor.execute("INSERT INTO enrollment_items (enrollment_id, offering_id) VALUES (%s, %s)", (new_enr_id, oid))
                    except Exception:
                        pass

                added_count += 1

            conn.commit()
            if added_count > 0:
                flash(f"Successfully enrolled {student['first_name']} {student['last_name']} in {added_count} course(s)!", 'success')
            else:
                flash('Student is already enrolled in all selected course offerings.', 'info')
            return redirect(url_for('student_profile', student_id=student_id))
        except Exception as e:
            conn.rollback()
            flash(f'Enrollment failed: {str(e)}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('enroll', student_id=student_id))

    sec_expr = f"co.`{sec_col}`" if sec_col else "'A'"
    cap_expr = f"COALESCE(co.`{cap_col}`, 40)" if cap_col else "40"
    sched_expr = f"co.`{sched_col}`" if sched_col else "'TBA'"
    room_expr = f"co.`{room_col}`" if room_col else "'TBA'"

    sql_offerings = (
        f"SELECT co.offering_id, c.course_code, COALESCE(c.`{title_col}`, c.course_code) AS course_title, "
        f"COALESCE(c.units, 3) AS units, {sec_expr} AS section_name, {sched_expr} AS schedule, "
        f"{room_expr} AS room, {cap_expr} AS capacity, "
        f"(SELECT COUNT(*) FROM enrollments e WHERE e.offering_id = co.offering_id) AS enrolled_count "
        f"FROM course_offerings co JOIN courses c ON co.course_id = c.course_id ORDER BY c.course_code"
    )
    cursor.execute(sql_offerings)
    offerings = cursor.fetchall()

    cursor.execute("SELECT offering_id FROM enrollments WHERE student_id = %s", (student_id,))
    enrolled_offering_ids = {r['offering_id'] for r in cursor.fetchall()}

    cursor.close()
    conn.close()

    return render_template('enrollment_form.html', student=student, offerings=offerings, enrolled_offering_ids=enrolled_offering_ids)




@app.route('/courses/<int:course_id>/edit', methods=['GET', 'POST'], endpoint='course_edit')
@login_required
def course_edit(course_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    if request.method == 'POST':
        code = request.form.get('course_code')
        title = request.form.get('course_title')
        units = request.form.get('units', 3)
        try:
            cursor.execute("""
                UPDATE courses 
                SET course_code = %s, course_title = %s, units = %s 
                WHERE course_id = %s
            """, (code, title, units, course_id))
            conn.commit()
            flash('Course updated successfully!', 'success')
        except Exception as e:
            flash(f'Error updating course: {str(e)}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('courses'))

    cursor.execute("SELECT * FROM courses WHERE course_id = %s", (course_id,))
    course = cursor.fetchone()
    cursor.close()
    conn.close()
    if not course:
        flash('Course record not found.', 'danger')
        return redirect(url_for('courses'))
    return render_template('course_form.html', course=course)

@app.route('/courses/<int:course_id>/delete', methods=['POST', 'GET'], endpoint='course_delete')
@login_required
def course_delete(course_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM courses WHERE course_id = %s", (course_id,))
        conn.commit()
        flash('Course deleted successfully!', 'success')
    except Exception as e:
        flash(f'Error deleting course: {str(e)}', 'danger')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('courses'))




@app.route('/reports/student_enrollment', endpoint='student_enrollment_report')
@login_required
def student_enrollment_report():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    
    cursor.execute("SELECT * FROM students ORDER BY last_name, first_name")
    students_list = cursor.fetchall()
    
    student_id = request.args.get('student_id', type=int)
    selected_student = None
    enrolled_courses = []
    
    if student_id:
        cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
        selected_student = cursor.fetchone()
        
        if selected_student:
            try:
                cursor.execute("""
                    SELECT e.enrollment_id, e.enrollment_date, c.course_code, 
                           COALESCE(c.course_title, c.course_code) AS course_title, 
                           COALESCE(c.units, 3) AS units
                    FROM enrollments e
                    JOIN course_offerings co ON e.offering_id = co.offering_id
                    JOIN courses c ON co.course_id = c.course_id
                    WHERE e.student_id = %s
                """, (student_id,))
                enrolled_courses = cursor.fetchall()
            except Exception:
                try:
                    cursor.execute("""
                        SELECT e.enrollment_id, e.enrollment_date, c.course_code,
                               COALESCE(c.course_title, c.course_code) AS course_title,
                               COALESCE(c.units, 3) AS units
                        FROM enrollment_items ei
                        JOIN enrollments e ON ei.enrollment_id = e.enrollment_id
                        JOIN course_offerings co ON ei.offering_id = co.offering_id
                        JOIN courses c ON co.course_id = c.course_id
                        WHERE e.student_id = %s
                    """, (student_id,))
                    enrolled_courses = cursor.fetchall()
                except Exception:
                    enrolled_courses = []
                
    cursor.close()
    conn.close()
    
    return render_template(
        'student_enrollment_report.html',
        students=students_list,
        selected_student=selected_student,
        enrolled_courses=enrolled_courses,
        student_id=student_id
    )




# ==============================================================================
# LABS 26-29: RBAC GUARD, COMPLETE INTEGRATION HEALTH CHECK & ERROR HANDLERS
# ==============================================================================

@app.before_request
def enforce_rbac_and_session():
    public_prefixes = ('/login', '/register', '/logout', '/static', '/system/health')
    path = request.path

    if path == '/' or path.startswith(public_prefixes):
        return None

    role = session.get('role')
    user_id = session.get('user_id')

    if not role and not user_id:
        return redirect('/login')

    # Restrict student accounts from accessing admin-only modules (Lab 27)
    admin_only_prefixes = (
        '/admin',
        '/students',
        '/courses',
        '/course_offerings',
        '/offerings',
        '/reports',
        '/export_students_csv',
        '/import_students_csv',
        '/fees'
    )
    if role == 'student' and path.startswith(admin_only_prefixes):
        abort(403)

    # Prevent students from viewing another student's profile, COR, or SOA
    if role == 'student' and session.get('student_id'):
        own_id = int(session.get('student_id'))
        match = re.search(r'/(?:student|statement_of_account|enrollment/confirmation|enrollment)/(\d+)', path)
        if match:
            target_id = int(match.group(1))
            if target_id != own_id:
                abort(403)


@app.route('/system/health')
def system_health():
    from flask import jsonify
    db_status = "disconnected"
    tables_count = 0
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SHOW TABLES")
        tables = cursor.fetchall()
        tables_count = len(tables)
        db_status = "connected"
        cursor.close()
        conn.close()
    except Exception as e:
        db_status = f"error: {str(e)}"

    return jsonify({
        "status": "ok" if db_status == "connected" else "degraded",
        "database": db_status,
        "tables_detected": tables_count,
        "registered_routes": len(app.url_map._rules)
    })


@app.errorhandler(403)
def forbidden_error(e):
    return render_template('403.html'), 403


@app.errorhandler(404)
def not_found_error(e):
    return render_template('404.html'), 404


@app.errorhandler(500)
def internal_server_error(e):
    return render_template('500.html'), 500




@app.route('/reports/enrollment_summary', endpoint='enrollment_summary_report')
@login_required
def enrollment_summary_report():
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    stats = {'total_students': 0, 'total_courses': 0, 'total_offerings': 0, 'total_enrollments': 0}
    course_summary = []

    for key, table in [('total_students', 'students'), ('total_courses', 'courses'),
                       ('total_offerings', 'course_offerings'), ('total_enrollments', 'enrollments')]:
        try:
            cursor.execute(f"SELECT COUNT(*) AS cnt FROM {table}")
            stats[key] = cursor.fetchone()['cnt']
        except Exception:
            pass

    try:
        cursor.execute("""
            SELECT c.course_code,
                   COALESCE(c.course_title, c.course_code) AS course_title,
                   COALESCE(c.units, 3) AS units,
                   COUNT(e.enrollment_id) AS enrolled_count
            FROM courses c
            LEFT JOIN course_offerings co ON c.course_id = co.course_id
            LEFT JOIN enrollments e ON co.offering_id = e.offering_id
            GROUP BY c.course_id, c.course_code, c.course_title, c.units
            ORDER BY c.course_code
        """)
        course_summary = cursor.fetchall()
    except Exception:
        course_summary = []

    cursor.close()
    conn.close()
    return render_template('enrollment_summary.html', stats=stats, course_summary=course_summary)




@app.route('/enrollment/confirmation/<int:student_id>', endpoint='enrollment_confirmation')
@login_required
def enrollment_confirmation(student_id):
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    # 1. Look up by student_id first
    cursor.execute("SELECT * FROM students WHERE student_id = %s", (student_id,))
    student = cursor.fetchone()

    # 2. Fallback: if student_id was actually an enrollment_id, resolve the student
    if not student:
        try:
            cursor.execute("""
                SELECT s.* FROM students s
                JOIN enrollments e ON s.student_id = e.student_id
                WHERE e.enrollment_id = %s
            """, (student_id,))
            student = cursor.fetchone()
        except Exception:
            student = None

    if not student:
        cursor.close()
        conn.close()
        abort(404)

    actual_student_id = student['student_id']
    enrolled_courses = []

    try:
        cursor.execute("""
            SELECT e.enrollment_id, e.enrollment_date, c.course_code,
                   COALESCE(c.course_title, c.course_code) AS course_title,
                   COALESCE(c.units, 3) AS units
            FROM enrollments e
            JOIN course_offerings co ON e.offering_id = co.offering_id
            JOIN courses c ON co.course_id = c.course_id
            WHERE e.student_id = %s
        """, (actual_student_id,))
        enrolled_courses = cursor.fetchall()
    except Exception:
        try:
            cursor.execute("""
                SELECT e.enrollment_id, e.enrollment_date, c.course_code,
                       COALESCE(c.course_title, c.course_code) AS course_title,
                       COALESCE(c.units, 3) AS units
                FROM enrollment_items ei
                JOIN enrollments e ON ei.enrollment_id = e.enrollment_id
                JOIN course_offerings co ON ei.offering_id = co.offering_id
                JOIN courses c ON co.course_id = c.course_id
                WHERE e.student_id = %s
            """, (actual_student_id,))
            enrolled_courses = cursor.fetchall()
        except Exception:
            enrolled_courses = []

    total_units = sum(int(row.get('units') or 3) for row in enrolled_courses)

    cursor.close()
    conn.close()

    return render_template(
        'enrollment_confirmation.html',
        student=student,
        enrolled_courses=enrolled_courses,
        total_units=total_units
    )


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5001, debug=False)