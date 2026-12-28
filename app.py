import os
import csv
import json
from io import StringIO
from pathlib import Path
from collections import defaultdict
from operator import attrgetter
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, Response, session, send_from_directory
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, timedelta
from dotenv import load_dotenv
from models import db, User, Exercise, WorkoutSession, WorkoutLog, PersonalRecord, WeightLog, BloodworkLog, FoodPreset, ProteinLog, StreakLog, DailySteps, JournalEntry
from sqlalchemy import event, text, inspect, func
from sqlalchemy.orm import selectinload
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
import click
import pytz
from security import LoginThrottle, check_same_origin, set_security_headers
from wrapped import build_wrapped, default_wrapped_year

load_dotenv()

# Constants
EXERCISE_TYPES = ['Pull', 'Push', 'Legs', 'Core', 'Cardio', 'Compound']
AMSTERDAM_TZ = pytz.timezone('Europe/Amsterdam')

def now_amsterdam():
    """Get current datetime in Amsterdam timezone as naive datetime for database storage"""
    return datetime.now(AMSTERDAM_TZ).replace(tzinfo=None)

app = Flask(__name__)

_database_url = os.getenv('DATABASE_URL', 'sqlite:///workout.db')
# Production here means "not a local sqlite dev run": either Railway sets its own
# environment variable, or we're pointed at a real Postgres database.
IS_PRODUCTION = bool(os.getenv('RAILWAY_ENVIRONMENT')) or _database_url.startswith(
    ('postgres://', 'postgresql://')
)

_secret_key = os.getenv('SECRET_KEY')
if not _secret_key:
    if IS_PRODUCTION:
        # Falling back to a hardcoded key in production would let anyone who has
        # read this source forge a signed session cookie, so refuse to start.
        raise RuntimeError(
            'SECRET_KEY environment variable must be set in production. '
            'Without it, session cookies could be forged by anyone with access '
            'to this source code.'
        )
    _secret_key = 'dev-secret-key-change-in-production'
app.config['SECRET_KEY'] = _secret_key

app.config['SQLALCHEMY_DATABASE_URI'] = _database_url
# Normalize DATABASE_URL to use psycopg (version 3) driver
if app.config['SQLALCHEMY_DATABASE_URI'].startswith('postgres://'):
    app.config['SQLALCHEMY_DATABASE_URI'] = app.config['SQLALCHEMY_DATABASE_URI'].replace('postgres://', 'postgresql+psycopg://')
elif app.config['SQLALCHEMY_DATABASE_URI'].startswith('postgresql://'):
    app.config['SQLALCHEMY_DATABASE_URI'] = app.config['SQLALCHEMY_DATABASE_URI'].replace('postgresql://', 'postgresql+psycopg://')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Database connection pool settings for better performance
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_size': 5,           # Number of connections to maintain in the pool (reduced for Railway)
    'pool_recycle': 300,      # Recycle connections after 5 minutes (shorter for cloud DB)
    'pool_pre_ping': True,    # Verify connections before using them
    'max_overflow': 5,        # Maximum additional connections when pool_size is exceeded
    'pool_timeout': 10        # Timeout for getting a connection from the pool (seconds)
}
# Session timeout: 20 minutes of inactivity
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=20)
# Session cookie hardening. SameSite=Lax keeps the browser from sending the
# cookie on cross-site form posts (CSRF); Secure keeps it off plain http once
# deployed behind Railway's https.
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = IS_PRODUCTION
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_SECURE'] = IS_PRODUCTION
# Cap request bodies so an oversized POST can't exhaust memory.
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024

app.before_request(check_same_origin)
app.after_request(set_security_headers)

db.init_app(app)

# Set statement timeout for PostgreSQL connections to prevent hanging queries
@event.listens_for(Engine, "connect")
def set_postgres_statement_timeout(dbapi_connection, connection_record):
    """Set a 30-second statement timeout for all PostgreSQL queries.
    
    This applies to both psycopg2 and psycopg3 connections.
    """
    # Check if this is a PostgreSQL connection (works for both psycopg2 and psycopg3)
    module_name = dbapi_connection.__class__.__module__
    if 'psycopg' in module_name or 'pg8000' in module_name:
        try:
            cursor = dbapi_connection.cursor()
            cursor.execute("SET statement_timeout = '30s'")
            cursor.close()
        except Exception:
            # Catch all exceptions to ensure connection setup never fails
            # Log only the error type to avoid exposing sensitive details
            app.logger.debug(f'Could not set statement timeout on {module_name}')

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

def resync_id_sequence(model):
    """Fast-forward a table's Postgres id sequence past the largest existing id.

    Rows inserted with an explicit id (a manual backfill, a restore) don't advance
    the sequence, so the next auto-generated id collides with them and the INSERT
    fails on the primary key. Each failed attempt burns one sequence value, which
    is why such an error clears itself after enough retries. No-op on SQLite,
    which has no sequences.
    """
    if db.engine.dialect.name != 'postgresql':
        return False

    table = model.__tablename__
    try:
        db.session.execute(text(
            "SELECT setval(pg_get_serial_sequence(:table, 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)"
        ), {'table': table})
        db.session.commit()
        return True
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Could not resync id sequence for {table}: {e}')
        return False


DEFAULT_DEV_PASSWORD = 'admin123'


def admin_password():
    """ADMIN_PASSWORD, or the dev default only for local sqlite runs.

    In production a publicly known default would hand the account to anyone,
    so there it must be set explicitly.
    """
    password = os.getenv('ADMIN_PASSWORD')
    if password:
        return password
    return None if IS_PRODUCTION else DEFAULT_DEV_PASSWORD


# Auto-initialize database and admin user on startup
def init_app():
    """Initialize database tables and create admin user if needed"""
    with app.app_context():
        # Create all tables if they don't exist
        db.create_all()

        # Keep id sequences ahead of the data so inserts can't collide on the
        # primary key (see resync_id_sequence).
        for model in (User, Exercise, WorkoutSession, WorkoutLog, PersonalRecord,
                      WeightLog, BloodworkLog, FoodPreset, ProteinLog, StreakLog,
                      DailySteps, JournalEntry):
            resync_id_sequence(model)
        
        # Create admin user if it doesn't exist
        username = os.getenv('ADMIN_USERNAME', 'admin')

        user = User.query.filter_by(username=username).first()
        if not user:
            password = admin_password()
            if password is None:
                app.logger.error(
                    'ADMIN_PASSWORD is not set, so no admin user was created. '
                    'Set it to a strong password and restart.')
                return
            user = User(username=username, password=generate_password_hash(password))
            db.session.add(user)
            db.session.commit()
            app.logger.info(f'Admin user created: {username}')
        else:
            app.logger.info(f'Admin user already exists: {username}')
            if check_password_hash(user.password, DEFAULT_DEV_PASSWORD):
                app.logger.warning(
                    'SECURITY: the admin account still uses the default password '
                    '"%s". Change it now.', DEFAULT_DEV_PASSWORD)

# Run initialization
init_app()

def normalize_set_weight(exercise, weight):
    """Store "no extra load" on a bodyweight exercise as 0.0, never NULL.

    The add/edit forms leave the "Extra Weight (kg)" field blank for plain
    bodyweight sets, which used to be saved as NULL while a typed "0" was saved
    as 0.0. NULL-weight sets were then skipped by the PR check.
    """
    if weight is None and exercise.is_bodyweight and not exercise.is_cardio:
        return 0.0
    return weight


def effective_volume(log):
    """Return effective volume for a set, accounting for bodyweight exercises."""
    if log.reps is None:
        return 0
    weight = (log.bodyweight_kg or 0) + (log.weight or 0)
    return weight * log.reps

@app.route('/')
def index():
    if current_user.is_authenticated:
        # Calculate fun statistics for the landing page
        stats = {}
        
        # 1. Most favorite workout of all time (exercise with most workout logs)
        favorite_all_time = db.session.query(
            Exercise.name,
            db.func.count(WorkoutLog.id).label('count')
        ).join(
            WorkoutLog, Exercise.id == WorkoutLog.exercise_id
        ).join(
            WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
        ).filter(
            WorkoutSession.user_id == current_user.id
        ).group_by(
            Exercise.id, Exercise.name
        ).order_by(
            db.func.count(WorkoutLog.id).desc()
        ).first()
        
        stats['favorite_all_time'] = favorite_all_time.name if favorite_all_time else None
        stats['favorite_all_time_count'] = favorite_all_time.count if favorite_all_time else 0
        
        # 2. Most favorite workout of this year
        current_year = now_amsterdam().year
        year_start = datetime(current_year, 1, 1)
        
        favorite_this_year = db.session.query(
            Exercise.name,
            db.func.count(WorkoutLog.id).label('count')
        ).join(
            WorkoutLog, Exercise.id == WorkoutLog.exercise_id
        ).join(
            WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
        ).filter(
            WorkoutSession.user_id == current_user.id,
            WorkoutSession.start_time >= year_start
        ).group_by(
            Exercise.id, Exercise.name
        ).order_by(
            db.func.count(WorkoutLog.id).desc()
        ).first()
        
        stats['favorite_this_year'] = favorite_this_year.name if favorite_this_year else None
        stats['favorite_this_year_count'] = favorite_this_year.count if favorite_this_year else 0
        
        # 3. Highest weight lifted + corresponding exercise (max PR)
        max_pr = db.session.query(
            Exercise.name,
            PersonalRecord.weight,
            PersonalRecord.reps
        ).join(
            Exercise, PersonalRecord.exercise_id == Exercise.id
        ).filter(
            PersonalRecord.user_id == current_user.id,
            Exercise.is_cardio.is_(False)
        ).order_by(
            PersonalRecord.weight.desc()
        ).first()
        
        stats['max_pr_exercise'] = max_pr.name if max_pr else None
        stats['max_pr_weight'] = max_pr.weight if max_pr else 0
        stats['max_pr_reps'] = max_pr.reps if max_pr else 0
        
        # 4. Average weight lifted in last workout (excluding warmup sets)
        last_session = WorkoutSession.query.filter_by(
            user_id=current_user.id
        ).filter(
            WorkoutSession.end_time.isnot(None)
        ).order_by(
            WorkoutSession.end_time.desc()
        ).first()
        
        if last_session:
            # Calculate total weight and total reps from working sets only
            last_workout_stats = db.session.query(
                db.func.sum(WorkoutLog.weight * WorkoutLog.reps).label('total_weight'),
                db.func.sum(WorkoutLog.reps).label('total_reps')
            ).filter(
                WorkoutLog.session_id == last_session.id,
                WorkoutLog.set_type == 'working',
                WorkoutLog.weight.isnot(None)
            ).first()
            
            if last_workout_stats and last_workout_stats.total_reps and last_workout_stats.total_reps > 0:
                stats['avg_weight_last_workout'] = round(last_workout_stats.total_weight / last_workout_stats.total_reps, 2)
            else:
                stats['avg_weight_last_workout'] = 0
        else:
            stats['avg_weight_last_workout'] = 0
        
        stats['wrapped_year'] = default_wrapped_year(now_amsterdam())
        return render_template('landing.html', stats=stats)
    return redirect(url_for('login'))

@app.route('/sw.js')
def service_worker():
    """Serve the service worker from the site root.

    A service worker can only control pages inside its own directory, so
    serving it from /static/ would limit its scope to /static/ and leave every
    page of the app uncontrolled.
    """
    response = send_from_directory('static', 'sw.js')
    response.headers['Content-Type'] = 'application/javascript'
    # Always revalidate, so an updated worker is picked up on the next visit.
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/offline')
def offline():
    """Fallback page shown by the service worker when the network is down.

    Deliberately public and user-agnostic: it gets precached, and caching an
    authenticated page would store one user's data on disk.
    """
    return render_template('offline.html')


login_throttle = LoginThrottle()
# Checked against when the username doesn't exist, so a wrong username takes
# as long as a wrong password and response timing doesn't reveal which it was.
_DUMMY_PASSWORD_HASH = generate_password_hash('not-a-real-password')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    
    if request.method == 'POST':
        locked_for = login_throttle.remaining()
        if locked_for:
            # Don't even check the password while locked out, so the throttle
            # can't be worn down by continued guessing.
            flash(f'Too many failed attempts. Try again in {locked_for // 60 + 1} minute(s).', 'error')
            return render_template('login.html'), 429

        username = request.form.get('username', '')
        password = request.form.get('password', '')
        
        user = User.query.filter_by(username=username).first()
        password_ok = check_password_hash(user.password if user else _DUMMY_PASSWORD_HASH, password)
        
        if user and password_ok:
            login_throttle.reset()
            session.clear()
            login_user(user)
            session.permanent = True
            return redirect(url_for('index'))
        else:
            login_throttle.record_failure()
            flash('Invalid username or password', 'error')
            return render_template('login.html'), 401
    
    return render_template('login.html')

@app.route('/logout', methods=['POST'])
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/workout')
@login_required
def workout():
    # Get or create active session
    active_session = WorkoutSession.query.filter_by(
        user_id=current_user.id,
        end_time=None
    ).first()
    
    exercises = Exercise.query.order_by(Exercise.name).all()
    # Convert Exercise objects to dictionaries for JSON serialization
    exercises_list = [{'id': ex.id, 'name': ex.name, 'is_bodyweight': ex.is_bodyweight, 'is_cardio': ex.is_cardio} for ex in exercises]
    workout_logs = []
    
    start_epoch_ms = None
    if active_session:
        workout_logs = WorkoutLog.query.filter_by(session_id=active_session.id).order_by(WorkoutLog.created_at).all()
        start_epoch_ms = int(AMSTERDAM_TZ.localize(active_session.start_time).timestamp() * 1000)

    # Get last logged bodyweight_kg for the user (to pre-fill the field)
    last_bw_log = db.session.query(WorkoutLog.bodyweight_kg).join(
        WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
    ).filter(
        WorkoutSession.user_id == current_user.id,
        WorkoutLog.bodyweight_kg.isnot(None)
    ).order_by(WorkoutLog.id.desc()).first()
    last_bodyweight_kg = last_bw_log[0] if last_bw_log else None

    # Build a dict of best existing PRs keyed by exercise_id for the PR indicator
    best_subq = db.session.query(
        func.max(PersonalRecord.id).label('best_id')
    ).filter(
        PersonalRecord.user_id == current_user.id
    ).group_by(PersonalRecord.exercise_id).subquery()

    best_prs = PersonalRecord.query.join(
        best_subq, PersonalRecord.id == best_subq.c.best_id
    ).all()

    pr_by_exercise = {}
    for pr in best_prs:
        pr_by_exercise[pr.exercise_id] = {
            'weight': float(pr.weight) if pr.weight is not None else None,
            'reps': pr.reps,
            'calories': float(pr.calories) if pr.calories is not None else None,
        }

    # Determine which sets in the current session are potential PRs.
    # A set is a PR if it beats the historical best AND is the best set so far
    # in this session for that exercise (mirroring finish_workout PR logic).
    pr_set_ids = set()
    if active_session and workout_logs:
        session_best = {}  # exercise_id -> {'weight', 'reps', 'calories'}
        for log in workout_logs:
            if log.set_type != 'working':
                continue
            ex_id = log.exercise_id
            existing_pr = pr_by_exercise.get(ex_id)
            session_pr = session_best.get(ex_id)
            is_pr = False

            if log.weight is not None:
                weight = float(log.weight)
                reps = log.reps or 0
                beats_existing = (
                    not existing_pr
                    or existing_pr['weight'] is None
                    or weight > existing_pr['weight']
                    or (weight == existing_pr['weight'] and reps > (existing_pr['reps'] or 0))
                )
                beats_session = (
                    not session_pr
                    or weight > session_pr['weight']
                    or (weight == session_pr['weight'] and reps > session_pr['reps'])
                )
                is_pr = beats_existing and beats_session
                if beats_session:
                    session_best[ex_id] = {'weight': weight, 'reps': reps, 'calories': None}

            elif log.calories is not None:
                calories = float(log.calories)
                beats_existing = (
                    not existing_pr
                    or existing_pr['calories'] is None
                    or calories > existing_pr['calories']
                )
                beats_session = (
                    not session_pr
                    or calories > session_pr['calories']
                )
                is_pr = beats_existing and beats_session
                if beats_session:
                    session_best[ex_id] = {'weight': None, 'reps': None, 'calories': calories}

            if is_pr:
                pr_set_ids.add(log.id)

    # The steps card is only rendered when no workout is in progress, so skip
    # the queries entirely during a session.
    if active_session:
        steps_days = []
        steps_avg_7d = steps_avg_30d = None
    else:
        steps_days, steps_avg_7d, steps_avg_30d = get_step_summary(current_user.id)

    return render_template('workout.html',
                         active_session=active_session,
                         exercises=exercises_list,
                         workout_logs=workout_logs,
                         start_epoch_ms=start_epoch_ms,
                         pr_set_ids=pr_set_ids,
                         pr_by_exercise=pr_by_exercise,
                         last_bodyweight_kg=last_bodyweight_kg,
                         steps_days=steps_days,
                         steps_avg_7d=steps_avg_7d,
                         steps_avg_30d=steps_avg_30d)

def get_step_summary(user_id):
    """Return (loggable days, 7-day average, 30-day average) for a user.

    The loggable days are today and yesterday, each with its saved step count
    (None if there is no entry yet).

    Averages are taken over the days that actually have an entry, so a missed
    day does not count as zero and drag the average down.
    """
    today = now_amsterdam().date()

    yesterday = today - timedelta(days=1)
    saved = {entry.date: entry.steps for entry in DailySteps.query.filter(
        DailySteps.user_id == user_id,
        DailySteps.date.in_([today, yesterday])
    )}
    loggable_days = [
        {'label': 'Today', 'date': today, 'steps': saved.get(today)},
        {'label': 'Yesterday', 'date': yesterday, 'steps': saved.get(yesterday)},
    ]

    def average_over(days):
        window_start = today - timedelta(days=days - 1)
        rows = db.session.query(DailySteps.steps).filter(
            DailySteps.user_id == user_id,
            DailySteps.date >= window_start,
            DailySteps.date <= today
        ).all()
        if not rows:
            return None
        return round(sum(row[0] for row in rows) / len(rows))

    return loggable_days, average_over(7), average_over(30)


@app.route('/steps/log', methods=['POST'])
@login_required
def steps_log():
    """Set the step count for today or yesterday. One row per day - re-submitting overwrites it."""
    steps_str = request.form.get('steps', '').strip()

    try:
        steps = int(steps_str)
    except (ValueError, TypeError):
        flash('Please enter a valid step count.', 'error')
        return redirect(url_for('workout'))

    if not (0 <= steps <= 200000):
        flash('Step count must be between 0 and 200,000.', 'error')
        return redirect(url_for('workout'))

    # The form posts the actual date rather than "today"/"yesterday", so a page
    # left open past midnight still saves to the day that was picked.
    today = now_amsterdam().date()
    day_labels = {today: 'today', today - timedelta(days=1): 'yesterday'}
    date_str = request.form.get('date', '').strip()
    try:
        log_date = datetime.strptime(date_str, '%Y-%m-%d').date() if date_str else today
    except ValueError:
        log_date = None
    if log_date not in day_labels:
        flash('Steps can only be logged for today or yesterday.', 'error')
        return redirect(url_for('workout'))

    def write_steps():
        entry = DailySteps.query.filter_by(user_id=current_user.id, date=log_date).first()
        if entry:
            entry.steps = steps
        else:
            entry = DailySteps(user_id=current_user.id, date=log_date, steps=steps)
            db.session.add(entry)
        db.session.commit()

    try:
        try:
            write_steps()
        except IntegrityError as e:
            # A stale id sequence hands out an id that's already taken. Repair the
            # sequence and write once more rather than making the user retry.
            db.session.rollback()
            if 'daily_steps_pkey' not in str(e.orig):
                raise
            app.logger.warning(f'daily_steps id sequence out of sync, resyncing: {e.orig}')
            if not resync_id_sequence(DailySteps):
                raise
            write_steps()
        flash(f'Logged {steps:,} steps for {day_labels[log_date]}.', 'success')
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Error logging steps: {str(e)}')
        flash('Error saving step count.', 'error')

    return redirect(url_for('workout'))


@app.route('/workout/start', methods=['POST'])
@login_required
def start_workout():
    try:
        # Check if there's already an active session
        active_session = WorkoutSession.query.filter_by(
            user_id=current_user.id,
            end_time=None
        ).first()
        
        if not active_session:
            session = WorkoutSession(user_id=current_user.id, start_time=now_amsterdam())
            db.session.add(session)
            db.session.commit()
            flash('Workout session started!', 'success')
        
        return redirect(url_for('workout'))
    except SQLAlchemyError as e:
        db.session.rollback()
        # Log only the error type to avoid exposing sensitive database details
        app.logger.error(f'Database error starting workout session: {type(e).__name__}')
        flash('Unable to start workout session. Please try again.', 'danger')
        return redirect(url_for('workout'))

@app.route('/workout/add_set', methods=['POST'])
@login_required
def add_set():
    active_session = WorkoutSession.query.filter_by(
        user_id=current_user.id,
        end_time=None
    ).first()
    
    if not active_session:
        flash('Please start a workout session first', 'error')
        return redirect(url_for('workout'))
    
    exercise_id = request.form.get('exercise_id')
    reps = request.form.get('reps')
    weight = request.form.get('weight')
    set_type = request.form.get('set_type', 'working')
    
    # Validate set_type
    if set_type not in ['working', 'warmup']:
        flash('Invalid set type', 'error')
        return redirect(url_for('workout'))
    
    # Validate exercise_id
    if not exercise_id:
        flash('Please select an exercise', 'error')
        return redirect(url_for('workout'))
    
    try:
        exercise_id_int = int(exercise_id)
    except (ValueError, TypeError):
        flash('Invalid exercise selection', 'error')
        return redirect(url_for('workout'))
    
    # Get exercise
    exercise = Exercise.query.get(exercise_id_int)
    if not exercise:
        flash('Exercise not found', 'error')
        return redirect(url_for('workout'))
    
    # Handle cardio vs non-cardio exercises
    if exercise.is_cardio:
        # For cardio: weight = calories, reps = time_minutes
        calories_float = None
        if weight:
            try:
                calories_float = float(weight)
                if calories_float < 0 or calories_float > 10000:
                    flash('Calories must be between 0 and 10000', 'error')
                    return redirect(url_for('workout'))
            except (ValueError, TypeError):
                flash('Invalid calories value', 'error')
                return redirect(url_for('workout'))
        
        time_float = None
        if reps:
            try:
                time_float = float(reps)
                if time_float < 0.5 or time_float > 1000:
                    flash('Time must be between 0.5 and 1000 minutes', 'error')
                    return redirect(url_for('workout'))
            except (ValueError, TypeError):
                flash('Invalid time value', 'error')
                return redirect(url_for('workout'))
        
        if time_float is None:
            flash('Time is required for cardio exercises', 'error')
            return redirect(url_for('workout'))
        
        # Get the current set number for this exercise in this session
        last_set = WorkoutLog.query.filter_by(
            session_id=active_session.id,
            exercise_id=exercise.id
        ).order_by(WorkoutLog.set_number.desc()).first()
        
        set_number = (last_set.set_number + 1) if last_set else 1
        
        # Add workout log for cardio
        workout_log = WorkoutLog(
            session_id=active_session.id,
            exercise_id=exercise.id,
            set_number=set_number,
            calories=calories_float,
            time_minutes=time_float,
            set_type=set_type
        )
    else:
        # For non-cardio: regular weight and reps
        try:
            reps_int = int(reps)
            if reps_int < 1 or reps_int > 1000:
                flash('Reps must be between 1 and 1000', 'error')
                return redirect(url_for('workout'))
        except (ValueError, TypeError):
            flash('Invalid reps value', 'error')
            return redirect(url_for('workout'))
        
        weight_float = None
        if weight:
            try:
                weight_float = float(weight)
                if weight_float < 0 or weight_float > 10000:
                    flash('Weight must be between 0 and 10000 kg', 'error')
                    return redirect(url_for('workout'))
            except (ValueError, TypeError):
                flash('Invalid weight value', 'error')
                return redirect(url_for('workout'))
        
        bodyweight_kg_float = None
        if exercise.is_bodyweight:
            bodyweight_kg_raw = request.form.get('bodyweight_kg')
            if bodyweight_kg_raw:
                try:
                    bodyweight_kg_float = float(bodyweight_kg_raw)
                    if bodyweight_kg_float < 20 or bodyweight_kg_float > 300:
                        flash('Bodyweight must be between 20 and 300 kg', 'error')
                        return redirect(url_for('workout'))
                except (ValueError, TypeError):
                    flash('Invalid bodyweight value', 'error')
                    return redirect(url_for('workout'))
        
        # Get the current set number for this exercise in this session
        last_set = WorkoutLog.query.filter_by(
            session_id=active_session.id,
            exercise_id=exercise.id
        ).order_by(WorkoutLog.set_number.desc()).first()
        
        set_number = (last_set.set_number + 1) if last_set else 1
        
        # Add workout log for non-cardio
        workout_log = WorkoutLog(
            session_id=active_session.id,
            exercise_id=exercise.id,
            set_number=set_number,
            reps=reps_int,
            weight=normalize_set_weight(exercise, weight_float),
            bodyweight_kg=bodyweight_kg_float,
            set_type=set_type
        )
    
    db.session.add(workout_log)
    db.session.commit()
    
    # Note: PRs are updated when the workout is finished, not during the session
    
    flash('Set added successfully!', 'success')
    return redirect(url_for('workout'))

@app.route('/workout/finish', methods=['POST'])
@login_required
def finish_workout():
    active_session = WorkoutSession.query.filter_by(
        user_id=current_user.id,
        end_time=None
    ).first()
    
    if active_session:
        # Get all workout logs for this session
        all_logs = WorkoutLog.query.filter_by(session_id=active_session.id).all()
        
        if not all_logs:
            # No sets were logged, treat as cancelled workout
            db.session.delete(active_session)
            db.session.commit()
            flash('No sets were logged: workout cancelled!', 'info')
        else:
            # Process working sets from this session and update PRs
            for log in all_logs:
                if log.set_type == 'working':
                    # Coalesce NULL weight on bodyweight sets (older rows) so they still count.
                    weight = normalize_set_weight(log.exercise, log.weight)
                    if weight is not None:
                        update_pr(current_user.id, log.exercise_id, weight=weight, reps=log.reps)
                    elif log.calories is not None:
                        update_pr(current_user.id, log.exercise_id, calories=log.calories, time_minutes=log.time_minutes)
            
            # Mark session as finished
            active_session.end_time = now_amsterdam()
            duration = (active_session.end_time - active_session.start_time).total_seconds() / 60
            active_session.duration_minutes = int(duration)
            db.session.commit()
            flash(f'Workout finished! Duration: {int(duration)} minutes', 'success')
    
    return redirect(url_for('workout'))

@app.route('/workout/cancel', methods=['POST'])
@login_required
def cancel_workout():
    active_session = WorkoutSession.query.filter_by(
        user_id=current_user.id,
        end_time=None
    ).first()
    
    if active_session:
        db.session.delete(active_session)
        db.session.commit()
        flash('Workout cancelled successfully. All logged exercises have been removed.', 'info')
    
    return redirect(url_for('workout'))

@app.route('/workout/delete_set/<int:log_id>', methods=['POST'])
@login_required
def delete_set(log_id):
    # Get the workout log entry
    workout_log = WorkoutLog.query.get_or_404(log_id)
    
    # Verify the log belongs to the current user's active session
    active_session = WorkoutSession.query.filter_by(
        user_id=current_user.id,
        end_time=None
    ).first()
    
    if not active_session or workout_log.session_id != active_session.id:
        flash('This set cannot be deleted because it does not belong to your active workout session', 'error')
        return redirect(url_for('workout'))
    
    # Delete the set
    db.session.delete(workout_log)
    db.session.commit()
    flash('Set deleted successfully', 'success')

    return redirect(url_for('workout'))

@app.route('/workout/edit_set/<int:log_id>', methods=['POST'])
@login_required
def edit_set(log_id):
    """Correct the values of a set already logged in the active session.

    Only the measurements are editable, not which exercise the set belongs to --
    changing that would move the set between exercise groups and renumber both.
    PRs are written when the workout is finished, so nothing needs recalculating
    here.
    """
    workout_log = WorkoutLog.query.get_or_404(log_id)

    # Verify the log belongs to the current user's active session
    active_session = WorkoutSession.query.filter_by(
        user_id=current_user.id,
        end_time=None
    ).first()

    if not active_session or workout_log.session_id != active_session.id:
        flash('This set cannot be edited because it does not belong to your active workout session', 'error')
        return redirect(url_for('workout'))

    exercise = workout_log.exercise
    weight = request.form.get('weight')
    reps = request.form.get('reps')
    set_type = request.form.get('set_type', workout_log.set_type)

    if set_type not in ['working', 'warmup']:
        flash('Invalid set type', 'error')
        return redirect(url_for('workout'))

    # Mirrors the validation in add_set so an edited set can never hold values
    # that adding one would have rejected.
    if exercise.is_cardio:
        # For cardio: weight field = calories, reps field = time_minutes
        calories_float = None
        if weight:
            try:
                calories_float = float(weight)
                if calories_float < 0 or calories_float > 10000:
                    flash('Calories must be between 0 and 10000', 'error')
                    return redirect(url_for('workout'))
            except (ValueError, TypeError):
                flash('Invalid calories value', 'error')
                return redirect(url_for('workout'))

        time_float = None
        if reps:
            try:
                time_float = float(reps)
                if time_float < 0 or time_float > 1440:
                    flash('Time must be between 0 and 1440 minutes', 'error')
                    return redirect(url_for('workout'))
            except (ValueError, TypeError):
                flash('Invalid time value', 'error')
                return redirect(url_for('workout'))

        if calories_float is None and time_float is None:
            flash('Enter calories or time for a cardio set', 'error')
            return redirect(url_for('workout'))

        workout_log.calories = calories_float
        workout_log.time_minutes = time_float
    else:
        try:
            reps_int = int(reps)
            if reps_int < 1 or reps_int > 1000:
                flash('Reps must be between 1 and 1000', 'error')
                return redirect(url_for('workout'))
        except (ValueError, TypeError):
            flash('Invalid reps value', 'error')
            return redirect(url_for('workout'))

        weight_float = None
        if weight:
            try:
                weight_float = float(weight)
                if weight_float < 0 or weight_float > 10000:
                    flash('Weight must be between 0 and 10000 kg', 'error')
                    return redirect(url_for('workout'))
            except (ValueError, TypeError):
                flash('Invalid weight value', 'error')
                return redirect(url_for('workout'))

        if exercise.is_bodyweight:
            bodyweight_kg_raw = request.form.get('bodyweight_kg')
            if bodyweight_kg_raw:
                try:
                    bodyweight_kg_float = float(bodyweight_kg_raw)
                    if bodyweight_kg_float < 20 or bodyweight_kg_float > 300:
                        flash('Bodyweight must be between 20 and 300 kg', 'error')
                        return redirect(url_for('workout'))
                    workout_log.bodyweight_kg = bodyweight_kg_float
                except (ValueError, TypeError):
                    flash('Invalid bodyweight value', 'error')
                    return redirect(url_for('workout'))
            else:
                workout_log.bodyweight_kg = None

        workout_log.reps = reps_int
        workout_log.weight = normalize_set_weight(exercise, weight_float)

    workout_log.set_type = set_type
    db.session.commit()

    flash('Set updated successfully', 'success')
    return redirect(url_for('workout'))

def update_pr(user_id, exercise_id, weight=None, reps=None, calories=None, time_minutes=None):
    """Add a new personal record if the new performance is better than the current best.

    For strength exercises: PR is the highest weight lifted; if weight equals the
    current best, more reps at that weight also counts as a new PR.
    For cardio exercises: PR is the most calories burned in a single set.

    Historical PR rows are preserved in the database; only a new row is inserted
    when performance improves.
    """
    if calories is not None:
        # Cardio PR: tracked by calories burned — find current best
        best = PersonalRecord.query.filter_by(
            user_id=user_id, exercise_id=exercise_id
        ).order_by(PersonalRecord.calories.desc().nullslast()).first()

        if not best or best.calories is None or calories > best.calories:
            pr = PersonalRecord(
                user_id=user_id,
                exercise_id=exercise_id,
                calories=calories,
                time_minutes=time_minutes
            )
            db.session.add(pr)
            db.session.commit()
    elif weight is not None:
        # Strength PR: tracked by weight lifted, then reps — find current best
        best = PersonalRecord.query.filter_by(
            user_id=user_id, exercise_id=exercise_id
        ).order_by(PersonalRecord.weight.desc().nullslast(), PersonalRecord.reps.desc().nullslast()).first()

        is_better = (
            not best
            or best.weight is None
            or weight > best.weight
            or (weight == best.weight and reps is not None and best.reps is not None and reps > best.reps)
        )
        if is_better:
            pr = PersonalRecord(
                user_id=user_id,
                exercise_id=exercise_id,
                weight=weight,
                reps=reps
            )
            db.session.add(pr)
            db.session.commit()


@app.route('/prs')
@login_required
def prs():
    # Subquery: for each exercise, find the id of the best (most recently inserted) PR.
    # Since update_pr() only inserts a new row when performance strictly improves,
    # the row with the highest id per exercise is always the current best PR.
    best_subq = db.session.query(
        func.max(PersonalRecord.id).label('best_id')
    ).filter(
        PersonalRecord.user_id == current_user.id
    ).group_by(PersonalRecord.exercise_id).subquery()

    personal_records = PersonalRecord.query.join(
        best_subq, PersonalRecord.id == best_subq.c.best_id
    ).all()
    
    # Group PRs by exercise type
    grouped_prs = defaultdict(list)
    
    for pr in personal_records:
        ex_type = pr.exercise.exercise_type or 'Uncategorized'
        grouped_prs[ex_type].append(pr)
    
    # Sort the groups to show in the order: Pull, Push, Legs, Core, Cardio, then others
    sorted_groups = []
    for ex_type in EXERCISE_TYPES:
        if ex_type in grouped_prs:
            sorted_groups.append((ex_type, grouped_prs[ex_type]))
    
    # Add any remaining types (Uncategorized or old types)
    for ex_type, prs_list in grouped_prs.items():
        if ex_type not in EXERCISE_TYPES:
            sorted_groups.append((ex_type, prs_list))
    
    return render_template('prs.html', grouped_prs=sorted_groups)

@app.route('/history')
@login_required
def history():
    # Get filter parameter
    filter_date = request.args.get('date', None)
    show_all = request.args.get('show_all', 'false').lower() == 'true'
    
    # Base query for completed workout sessions
    base_query = WorkoutSession.query.filter_by(
        user_id=current_user.id
    ).filter(
        WorkoutSession.end_time.isnot(None)
    )
    
    # The total count and the filter-button dates only need timestamps, so query
    # that one column instead of loading every session entity.
    start_times = base_query.with_entities(
        WorkoutSession.start_time
    ).order_by(WorkoutSession.start_time.desc()).all()
    total_workouts = len(start_times)

    # Extract the 5 most recent unique dates for filter buttons
    available_dates = []
    seen_dates = set()
    for (start_time,) in start_times:
        if len(available_dates) >= 5:
            break
        date_str = start_time.strftime('%Y-%m-%d')
        if date_str not in seen_dates:
            available_dates.append({
                'date': date_str,
                'display': start_time.strftime('%B %d, %Y')
            })
            seen_dates.add(date_str)

    # Eager-load the logs (and their exercises) for the sessions actually rendered.
    # Without this, the stats loop below issues one query per session, plus one per
    # exercise lookup.
    display_query = base_query.options(
        selectinload(WorkoutSession.workout_logs).selectinload(WorkoutLog.exercise)
    ).order_by(WorkoutSession.start_time.desc())

    # Filter sessions based on parameters
    if filter_date:
        # Filter by specific date
        try:
            filter_datetime = datetime.strptime(filter_date, '%Y-%m-%d')
            sessions = display_query.filter(
                WorkoutSession.start_time >= filter_datetime,
                WorkoutSession.start_time < filter_datetime + timedelta(days=1)
            ).all()
        except ValueError:
            flash('Invalid date format', 'error')
            sessions = display_query.limit(5).all()
    elif show_all:
        # Show all sessions
        sessions = display_query.all()
    else:
        # Default: show last 5 sessions
        sessions = display_query.limit(5).all()

    # Calculate statistics for each session
    session_data = []
    for session in sessions:
        logs = sorted(session.workout_logs, key=lambda l: l.created_at)
        
        # Calculate total volume (weight x reps for all working sets)
        total_volume = sum(
            effective_volume(log)
            for log in logs 
            if log.set_type == 'working' and not log.exercise.is_cardio
        )
        
        # Count unique exercises
        unique_exercises = len(set(log.exercise.name for log in logs))
        
        # Count total sets (working sets only)
        total_sets = sum(1 for log in logs if log.set_type == 'working')
        
        # Get exercise breakdown (working sets only, for history page display)
        exercise_breakdown = defaultdict(int)
        for log in logs:
            if log.set_type == 'working':
                exercise_breakdown[log.exercise.name] += 1

        # Build ordered exercise list for share card (all sets including warmup,
        # in chronological order of first appearance)
        exercise_order = []
        exercise_all_sets = defaultdict(int)
        for log in logs:
            if log.exercise.name not in exercise_all_sets:
                exercise_order.append(log.exercise.name)
            exercise_all_sets[log.exercise.name] += 1
        exercise_list_share = [[name, exercise_all_sets[name]] for name in exercise_order]

        session_data.append({
            'session': session,
            'total_volume': round(total_volume, 1),
            'unique_exercises': unique_exercises,
            'total_sets': total_sets,
            'exercise_breakdown': dict(exercise_breakdown),
            'exercise_list_share': exercise_list_share
        })
    
    return render_template('history.html', 
                          session_data=session_data,
                          available_dates=available_dates,
                          total_workouts=total_workouts,
                          showing_count=len(sessions),
                          filter_date=filter_date,
                          show_all=show_all)

@app.route('/weight-tracker')
@login_required
def weight_tracker():
    weight_logs = WeightLog.query.filter_by(user_id=current_user.id).order_by(WeightLog.logged_at.desc()).all()
    return render_template('weight_tracker.html', weight_logs=weight_logs, now=now_amsterdam())

@app.route('/weight-tracker/add', methods=['POST'])
@login_required
def add_weight_log():
    weight = request.form.get('weight')
    body_fat = request.form.get('body_fat_percentage')
    visceral_fat = request.form.get('visceral_fat')
    notes = request.form.get('notes', '').strip()
    log_date = request.form.get('log_date')
    
    # Validate and parse date
    # Note: All datetimes are stored as naive UTC datetimes for consistency
    if log_date:
        try:
            # Parse the date and treat it as UTC midnight
            logged_at = datetime.strptime(log_date, '%Y-%m-%d')
        except ValueError:
            flash('Invalid date format', 'error')
            return redirect(url_for('weight_tracker'))
    else:
        # Use current Amsterdam time when no date is provided
        logged_at = now_amsterdam()
    
    # Validate weight
    try:
        weight_float = float(weight)
        if weight_float <= 0 or weight_float > 500:
            flash('Weight must be between 0 and 500 kg', 'error')
            return redirect(url_for('weight_tracker'))
    except (ValueError, TypeError):
        flash('Invalid weight value', 'error')
        return redirect(url_for('weight_tracker'))
    
    # Validate body fat percentage
    body_fat_float = None
    if body_fat:
        try:
            body_fat_float = float(body_fat)
            if body_fat_float < 0 or body_fat_float > 100:
                flash('Body fat percentage must be between 0 and 100', 'error')
                return redirect(url_for('weight_tracker'))
        except (ValueError, TypeError):
            flash('Invalid body fat percentage value', 'error')
            return redirect(url_for('weight_tracker'))
    
    # Validate visceral fat
    visceral_fat_float = None
    if visceral_fat:
        try:
            visceral_fat_float = float(visceral_fat)
            if visceral_fat_float < 0 or visceral_fat_float > 100:
                flash('Visceral fat must be between 0 and 100', 'error')
                return redirect(url_for('weight_tracker'))
        except (ValueError, TypeError):
            flash('Invalid visceral fat value', 'error')
            return redirect(url_for('weight_tracker'))
    
    weight_log = WeightLog(
        user_id=current_user.id,
        weight=weight_float,
        body_fat_percentage=body_fat_float,
        visceral_fat=visceral_fat_float,
        notes=notes if notes else None,
        logged_at=logged_at
    )
    db.session.add(weight_log)
    db.session.commit()
    
    flash('Weight log added successfully!', 'success')
    return redirect(url_for('weight_tracker'))

@app.route('/weight-tracker/data')
@login_required
def weight_tracker_data():
    """API endpoint for weight tracker chart data"""
    weight_logs = WeightLog.query.filter_by(user_id=current_user.id).filter(
        WeightLog.logged_at.isnot(None)
    ).order_by(WeightLog.logged_at).all()
    
    data = {
        'dates': [log.logged_at.strftime('%Y-%m-%d') for log in weight_logs],
        'weights': [log.weight for log in weight_logs],
        'body_fat': [log.body_fat_percentage if log.body_fat_percentage else None for log in weight_logs],
        'visceral_fat': [log.visceral_fat if log.visceral_fat else None for log in weight_logs]
    }
    
    return jsonify(data)

@app.route('/exercises')
@login_required
def exercises():
    all_exercises = Exercise.query.all()
    
    # Group exercises by type
    grouped_exercises = defaultdict(list)
    
    for exercise in all_exercises:
        ex_type = exercise.exercise_type or 'Uncategorized'
        grouped_exercises[ex_type].append(exercise)
    
    # Sort exercises within each group alphabetically by name (case-insensitive)
    for ex_type in grouped_exercises:
        grouped_exercises[ex_type].sort(key=lambda e: e.name.lower())
    
    # Sort the groups to show in the order: Pull, Push, Legs, Core, Cardio, then others
    sorted_groups = []
    for ex_type in EXERCISE_TYPES:
        if ex_type in grouped_exercises:
            sorted_groups.append((ex_type, grouped_exercises[ex_type]))
    
    # Add any remaining types (Uncategorized or old types)
    for ex_type, exercises_list in grouped_exercises.items():
        if ex_type not in EXERCISE_TYPES:
            sorted_groups.append((ex_type, exercises_list))
    
    return render_template('exercises.html', grouped_exercises=sorted_groups, exercise_types=EXERCISE_TYPES)

@app.route('/exercises/add', methods=['POST'])
@login_required
def add_exercise():
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    exercise_type = request.form.get('exercise_type', '').strip()
    is_bodyweight = request.form.get('is_bodyweight') == 'on'
    is_cardio = request.form.get('is_cardio') == 'on'
    
    # Validate exercise name
    if not name or len(name) < 2:
        flash('Exercise name must be at least 2 characters', 'error')
        return redirect(url_for('exercises'))
    
    # Normalize name to title case
    name = name.title()
    
    # Check if exercise already exists. Ignores case, since an edited name can
    # have any casing (e.g. "RDL").
    existing_exercise = Exercise.query.filter(func.lower(Exercise.name) == name.lower()).first()
    if existing_exercise:
        flash('Exercise already exists', 'error')
        return redirect(url_for('exercises'))
    
    exercise = Exercise(
        name=name,
        description=description or None,
        exercise_type=exercise_type or None,
        is_bodyweight=is_bodyweight,
        is_cardio=is_cardio
    )
    db.session.add(exercise)
    db.session.commit()
    
    flash('Exercise added successfully!', 'success')
    return redirect(url_for('exercises'))

@app.route('/exercises/edit/<int:exercise_id>', methods=['GET', 'POST'])
@login_required
def edit_exercise(exercise_id):
    """Edit an exercise's name, type and description.

    The row is updated in place, so its id - and with it every logged set and PR -
    stays the same. The bodyweight and cardio flags are deliberately not editable:
    they decide how already logged sets are interpreted.
    """
    exercise = Exercise.query.get_or_404(exercise_id)

    # Keep an older type that is no longer in the list selectable, so saving
    # another field doesn't silently drop it.
    exercise_types = list(EXERCISE_TYPES)
    if exercise.exercise_type and exercise.exercise_type not in exercise_types:
        exercise_types.append(exercise.exercise_type)

    def render_form(form):
        return render_template('exercise_edit.html', exercise=exercise, form=form,
                               exercise_types=exercise_types)

    if request.method == 'GET':
        return render_form({
            'name': exercise.name,
            'exercise_type': exercise.exercise_type or '',
            'description': exercise.description or ''
        })

    form = {field: request.form.get(field, '').strip()
            for field in ('name', 'exercise_type', 'description')}

    # The name is saved as typed rather than title-cased like in add_exercise, so
    # casing can be corrected and names like "RDL" survive an edit.
    duplicate = Exercise.query.filter(
        func.lower(Exercise.name) == form['name'].lower(),
        Exercise.id != exercise.id
    ).first()
    error = None
    if not 2 <= len(form['name']) <= 100:
        error = 'Exercise name must be between 2 and 100 characters'
    elif form['exercise_type'] and form['exercise_type'] not in exercise_types:
        error = 'Please select a valid exercise type'
    elif duplicate:
        error = f'Another exercise is already called "{duplicate.name}"'
    if error:
        flash(error, 'error')
        return render_form(form)

    try:
        exercise.name = form['name']
        exercise.exercise_type = form['exercise_type'] or None
        exercise.description = form['description'] or None
        db.session.commit()
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Error updating exercise {exercise_id}: {str(e)}')
        flash('Error updating exercise', 'error')
        return render_form(form)

    flash('Exercise updated successfully!', 'success')
    return redirect(url_for('exercise_detail', exercise_id=exercise.id))

@app.route('/exercises/delete/<int:exercise_id>', methods=['POST'])
@login_required
def delete_exercise(exercise_id):
    exercise = Exercise.query.get(exercise_id)
    if not exercise:
        flash('Exercise not found', 'error')
        return redirect(url_for('exercises'))
    
    try:
        # Delete associated PRs for all users
        PersonalRecord.query.filter_by(exercise_id=exercise.id).delete()
        
        # Delete associated workout logs for all users
        WorkoutLog.query.filter_by(exercise_id=exercise.id).delete()
        
        # Now delete the exercise
        db.session.delete(exercise)
        db.session.commit()
        flash('Exercise deleted successfully!', 'success')
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error deleting exercise {exercise_id}: {str(e)}')
        flash('Error deleting exercise', 'error')
    
    return redirect(url_for('exercises'))

def detect_plateau(session_data, min_sessions=4, window=6, improvement_threshold=0.025):
    """Detect if an exercise has plateaued based on estimated 1RM and volume progression.

    Args:
        session_data: list of dicts with 'date', 'max_1rm', 'total_volume', sorted by date
        min_sessions: minimum sessions required for analysis
        window: number of recent sessions to analyze
        improvement_threshold: minimum fractional improvement to be considered progressing (2.5%)

    Returns:
        dict with 'status' (progressing/stagnating/plateau/insufficient_data) and metrics
    """
    if len(session_data) < min_sessions:
        return {
            'status': 'insufficient_data',
            'sessions_analyzed': len(session_data),
            'strength_improvement_pct': None,
            'volume_improvement_pct': None,
            'early_max_1rm': None,
            'recent_max_1rm': None,
            'early_avg_volume': None,
            'recent_avg_volume': None,
        }

    recent = session_data[-window:]
    mid = len(recent) // 2
    early = recent[:mid]
    latest = recent[mid:]

    early_max_1rm = max(s['max_1rm'] for s in early)
    recent_max_1rm = max(s['max_1rm'] for s in latest)
    early_avg_volume = sum(s['total_volume'] for s in early) / len(early)
    recent_avg_volume = sum(s['total_volume'] for s in latest) / len(latest)

    strength_improvement = (recent_max_1rm - early_max_1rm) / early_max_1rm if early_max_1rm > 0 else 0
    volume_improvement = (recent_avg_volume - early_avg_volume) / early_avg_volume if early_avg_volume > 0 else 0

    strength_plateau = strength_improvement < improvement_threshold
    volume_plateau = volume_improvement < improvement_threshold

    if strength_plateau and volume_plateau:
        status = 'plateau'
    elif strength_plateau or volume_plateau:
        status = 'stagnating'
    else:
        status = 'progressing'

    return {
        'status': status,
        'sessions_analyzed': len(recent),
        'strength_improvement_pct': round(strength_improvement * 100, 1),
        'volume_improvement_pct': round(volume_improvement * 100, 1),
        'early_max_1rm': round(early_max_1rm, 1),
        'recent_max_1rm': round(recent_max_1rm, 1),
        'early_avg_volume': round(early_avg_volume, 1),
        'recent_avg_volume': round(recent_avg_volume, 1),
    }


def _build_session_data_for_exercise(exercise_id, user_id):
    """Return per-session aggregated data for plateau detection."""
    logs = db.session.query(WorkoutLog, WorkoutSession).join(
        WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
    ).filter(
        WorkoutLog.exercise_id == exercise_id,
        WorkoutSession.user_id == user_id,
        WorkoutLog.set_type == 'working',
        WorkoutLog.weight.isnot(None),
        WorkoutLog.reps.isnot(None)
    ).order_by(WorkoutSession.start_time).all()

    session_data_dict = {}
    for log, session in logs:
        date = session.start_time.strftime('%Y-%m-%d')
        effective_weight = (log.bodyweight_kg or 0) + log.weight
        estimated_1rm = effective_weight * (1 + log.reps / 30)
        volume = effective_volume(log)
        if date not in session_data_dict:
            session_data_dict[date] = {'max_1rm': estimated_1rm, 'total_volume': volume}
        else:
            session_data_dict[date]['max_1rm'] = max(session_data_dict[date]['max_1rm'], estimated_1rm)
            session_data_dict[date]['total_volume'] += volume

    return [{'date': d, **v} for d, v in sorted(session_data_dict.items())]


@app.route('/plateaus')
@login_required
def plateaus():
    """Plateau detection dashboard showing analysis for all strength exercises."""
    exercises_with_data = db.session.query(Exercise).join(
        WorkoutLog, Exercise.id == WorkoutLog.exercise_id
    ).join(
        WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
    ).filter(
        WorkoutSession.user_id == current_user.id,
        WorkoutLog.set_type == 'working',
        WorkoutLog.weight.isnot(None),
        WorkoutLog.reps.isnot(None)
    ).distinct().order_by(Exercise.name).all()

    exercise_analyses = []
    for exercise in exercises_with_data:
        session_data = _build_session_data_for_exercise(exercise.id, current_user.id)
        info = detect_plateau(session_data)
        info['exercise'] = exercise
        info['total_sessions'] = len(session_data)
        exercise_analyses.append(info)

    status_order = {'plateau': 0, 'stagnating': 1, 'progressing': 2, 'insufficient_data': 3}
    exercise_analyses.sort(key=lambda x: status_order.get(x['status'], 4))

    counts = {
        'plateau': sum(1 for a in exercise_analyses if a['status'] == 'plateau'),
        'stagnating': sum(1 for a in exercise_analyses if a['status'] == 'stagnating'),
        'progressing': sum(1 for a in exercise_analyses if a['status'] == 'progressing'),
        'insufficient_data': sum(1 for a in exercise_analyses if a['status'] == 'insufficient_data'),
    }

    return render_template('plateaus.html', exercise_analyses=exercise_analyses, counts=counts)


@app.route('/wrapped')
@app.route('/wrapped/<int:year>')
@login_required
def wrapped(year=None):
    """Spotify-Wrapped-style year in review, shown as swipeable story slides."""
    today = now_amsterdam()
    if year is None:
        year = default_wrapped_year(today)
    if year < 2000 or year > today.year:
        return redirect(url_for('wrapped'))
    data = build_wrapped(current_user.id, year, today)
    return render_template('wrapped.html', year=year, data=data)


@app.route('/exercise/<int:exercise_id>')
@login_required
def exercise_detail(exercise_id):
    """Exercise detail page showing performance tracking and analytics"""
    exercise = Exercise.query.get_or_404(exercise_id)
    
    # Get all workout logs for this exercise by current user
    workout_logs = db.session.query(WorkoutLog, WorkoutSession).join(
        WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
    ).filter(
        WorkoutLog.exercise_id == exercise_id,
        WorkoutSession.user_id == current_user.id,
        WorkoutLog.set_type == 'working'  # Only count working sets
    ).order_by(WorkoutSession.start_time).all()
    
    # Get current PR for this exercise (highest id = most recently set, which is always the best)
    current_pr = PersonalRecord.query.filter_by(
        user_id=current_user.id,
        exercise_id=exercise_id
    ).order_by(PersonalRecord.id.desc()).first()
    
    # Calculate performance metrics
    performance_data = []
    volume_data = []
    cardio_data = []
    best_sets = {
        '1rm': None,
        '10rm': None
    }

    # Track dates seen to aggregate by session date
    session_dates = {}

    if exercise.is_cardio:
        # Aggregate cardio data per session date
        cardio_dates: dict[str, dict[str, float]] = {}
        for log, session in workout_logs:
            session_date = session.start_time.strftime('%Y-%m-%d')
            calories = log.calories or 0
            time_min = log.time_minutes or 0
            if session_date not in cardio_dates:
                cardio_dates[session_date] = {'calories': calories, 'time_minutes': time_min}
            else:
                cardio_dates[session_date]['calories'] = round(cardio_dates[session_date]['calories'] + calories, 1)
                cardio_dates[session_date]['time_minutes'] = round(cardio_dates[session_date]['time_minutes'] + time_min, 1)
        for date in sorted(cardio_dates.keys()):
            entry = cardio_dates[date]
            cal_per_min = round(entry['calories'] / entry['time_minutes'], 1) if entry['time_minutes'] else None
            cardio_data.append({
                'date': date,
                'calories': entry['calories'],
                'time_minutes': entry['time_minutes'],
                'cal_per_min': cal_per_min
            })
    else:
        for log, session in workout_logs:
            session_date = session.start_time.strftime('%Y-%m-%d')

            effective_weight = (log.bodyweight_kg or 0) + (log.weight or 0)
            if log.reps and effective_weight:
                # Calculate estimated 1RM using Epley formula: weight * (1 + reps/30)
                estimated_1rm = round(effective_weight * (1 + log.reps / 30), 1)
                volume = round(effective_volume(log), 1)

                # Track best max weight per session date for progression chart
                if session_date not in session_dates:
                    session_dates[session_date] = {
                        'max_weight': round(effective_weight, 1),
                        'total_volume': volume,
                        'estimated_1rm': estimated_1rm
                    }
                else:
                    session_dates[session_date]['max_weight'] = round(max(session_dates[session_date]['max_weight'], effective_weight), 1)
                    session_dates[session_date]['total_volume'] = round(session_dates[session_date]['total_volume'] + volume, 1)
                    session_dates[session_date]['estimated_1rm'] = round(max(session_dates[session_date]['estimated_1rm'], estimated_1rm), 1)

                # Track best sets by different criteria
                if not best_sets['1rm'] or estimated_1rm > best_sets['1rm']['estimated_1rm']:
                    best_sets['1rm'] = {
                        'weight': round(effective_weight, 1),
                        'reps': log.reps,
                        'estimated_1rm': estimated_1rm,
                        'date': session.start_time
                    }

                # Best 10-rep set
                if log.reps >= 10:
                    if not best_sets['10rm'] or effective_weight > best_sets['10rm']['weight']:
                        best_sets['10rm'] = {
                            'weight': round(effective_weight, 1),
                            'reps': log.reps,
                            'date': session.start_time
                        }

        # Convert session data to sorted lists for charts
        sorted_dates = sorted(session_dates.keys())
        for date in sorted_dates:
            performance_data.append({
                'date': date,
                'weight': session_dates[date]['max_weight'],
                'estimated_1rm': session_dates[date]['estimated_1rm']
            })
            volume_data.append({
                'date': date,
                'volume': session_dates[date]['total_volume']
            })
    
    # Calculate total statistics
    total_sets = len(workout_logs)
    total_workouts = len(set(log[1].id for log in workout_logs))

    # Plateau detection for this exercise
    plateau_session_data = _build_session_data_for_exercise(exercise_id, current_user.id)
    plateau_info = detect_plateau(plateau_session_data)

    return render_template(
        'exercise_detail.html',
        exercise=exercise,
        performance_data=performance_data,
        volume_data=volume_data,
        cardio_data=cardio_data,
        best_sets=best_sets,
        current_pr=current_pr,
        total_sets=total_sets,
        total_workouts=total_workouts,
        plateau_info=plateau_info
    )

@app.route('/health')
@login_required
def health():
    """Health dashboard with genomics data and bloodwork"""
    # Load genomics insights
    insights_path = Path('public/insights.json')
    genomics_data = None
    
    if insights_path.exists():
        try:
            with open(insights_path, 'r') as f:
                genomics_data = json.load(f)
        except Exception as e:
            app.logger.error(f'Error loading genomics data: {str(e)}')
            flash('Error loading genomics data', 'error')
    
    # Fetch latest bloodwork results
    latest_bloodwork = BloodworkLog.query.filter_by(user_id=current_user.id).order_by(BloodworkLog.test_date.desc()).first()
    
    # Fetch all bloodwork results for history
    all_bloodwork = BloodworkLog.query.filter_by(user_id=current_user.id).order_by(BloodworkLog.test_date.desc()).all()
    
    return render_template('health.html', genomics=genomics_data, latest_bloodwork=latest_bloodwork, all_bloodwork=all_bloodwork)

@app.route('/health/bloodwork/add', methods=['POST'])
@login_required
def add_bloodwork():
    """Add new bloodwork results"""
    try:
        # Get form data
        test_date_str = request.form.get('test_date')
        test_date = datetime.strptime(test_date_str, '%Y-%m-%d') if test_date_str else now_amsterdam()
        
        # Create new bloodwork log
        bloodwork = BloodworkLog(
            user_id=current_user.id,
            test_date=test_date,
            notes=request.form.get('notes', '')
        )
        
        # Priority 1: Gym Bro Essentials
        if request.form.get('testosterone_total'):
            bloodwork.testosterone_total = float(request.form.get('testosterone_total'))
        if request.form.get('testosterone_free'):
            bloodwork.testosterone_free = float(request.form.get('testosterone_free'))
        if request.form.get('shbg'):
            bloodwork.shbg = float(request.form.get('shbg'))
        if request.form.get('oestradiol'):
            bloodwork.oestradiol = float(request.form.get('oestradiol'))
        if request.form.get('prolactin'):
            bloodwork.prolactin = float(request.form.get('prolactin'))
        
        # Priority 2: Metabolic Health
        if request.form.get('hba1c'):
            bloodwork.hba1c = float(request.form.get('hba1c'))
        if request.form.get('glucose_fasting'):
            bloodwork.glucose_fasting = float(request.form.get('glucose_fasting'))
        if request.form.get('insulin_fasting'):
            bloodwork.insulin_fasting = float(request.form.get('insulin_fasting'))
        if request.form.get('homa_index'):
            bloodwork.homa_index = float(request.form.get('homa_index'))
        
        db.session.add(bloodwork)
        db.session.commit()
        flash('Bloodwork results added successfully!', 'success')
    except ValueError as e:
        db.session.rollback()
        flash('Invalid input. Please enter valid numbers.', 'error')
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error adding bloodwork: {str(e)}')
        flash('Error adding bloodwork results', 'error')
    
    return redirect(url_for('health'))

@app.route('/health/bloodwork/data')
@login_required
def bloodwork_chart_data():
    """Get bloodwork data formatted for chart (normalized percentages)"""
    latest = BloodworkLog.query.filter_by(user_id=current_user.id).order_by(BloodworkLog.test_date.desc()).first()
    
    if not latest:
        return jsonify({'labels': [], 'data': []})
    
    # Get all metrics with values
    labels = []
    data = []
    
    for field_name, ref_info in BloodworkLog.REFERENCE_RANGES.items():
        value = getattr(latest, field_name, None)
        if value is not None:
            percentage = latest.get_percentage_of_range(field_name)
            if percentage is not None:
                labels.append(ref_info['name'])
                data.append(percentage)
    
    return jsonify({
        'labels': labels,
        'data': data,
        'test_date': latest.test_date.strftime('%Y-%m-%d')
    })

# ---------------------------------------------------------------------------
# Workout Programs – pre-rendered, no database table required.
# To add a new program, append a dict to WORKOUT_PROGRAMS below.
# ---------------------------------------------------------------------------

WORKOUT_PROGRAMS = [
    {
        'id': 'heavy-duty-5day',
        'name': 'Heavy Duty 5-Day Split',
        'description': (
            'High-intensity 5-day split built around single working sets taken to '
            'failure. Each muscle group is trained twice per week across Upper and '
            'Lower days with two full rest days; neck work is built into Days 1 and 6.'
        ),
        'note': (
            '1 lightweight warmup set before any of the sets '
            '(only if the targeted muscles have not been hit yet in that session).'
        ),
        'days': [
            {
                'label': 'Day 1: Upper',
                'avg_time': '35–50 min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Machine Row',          'prescription': '1× to failure'},
                    {'name': 'Incline Dumbbell Press',       'prescription': '1× to failure'},
                    {'name': 'Pec Deck',                     'prescription': '1× to failure'},
                    {'name': 'Lateral Raises',               'prescription': '1× dropset to failure'},
                    {'name': 'Lying Neck Curl',              'prescription': '3× to failure'},
                    {'name': 'Uphill Treadmill',             'prescription': '5–10 min', 'optional': True},
                ],
            },
            {
                'label': 'Day 2: Lower + Core',
                'avg_time': '40–50 min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Leg Curl',                        'prescription': '1× to failure'},
                    {'name': 'Squat',                                   'prescription': '1× to failure'},
                    {'name': 'Leg Extension',                           'prescription': '1× to failure'},
                    {'name': 'Hip Abduction',                           'prescription': '1× to failure'},
                    {'name': 'Smith Machine Standing Calf Raises',      'prescription': '1× to failure'},
                    {'name': 'Machine Crunch',                          'prescription': '2× to failure'},
                ],
            },
            {
                'label': 'Day 3: Rest',
                'avg_time': '',
                'rest': True,
                'exercises': [],
            },
            {
                'label': 'Day 4: Upper + Core',
                'avg_time': '25–40 min',
                'rest': False,
                'exercises': [
                    {'name': '(Close-Grip) Lat Pulldown',   'prescription': '1× to failure'},
                    {'name': 'Dips',                         'prescription': '1× to failure'},
                    {'name': 'Seated Machine Shoulder Press','prescription': '1× to failure'},
                    {'name': 'Standing Barbell Curl',        'prescription': '1× to failure'},
                    {'name': 'Cable Tricep Pushdown',        'prescription': '1× to failure'},
                    {'name': 'Lying Leg Raises',             'prescription': '2× to failure'},
                ],
            },
            {
                'label': 'Day 5: Lower',
                'avg_time': '25–35 min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Leg Curl',                   'prescription': '1× to failure'},
                    {'name': 'Leg Extension (pre-exhaust) → Leg Press', 'prescription': '1× superset to failure'},
                    {'name': 'Back Extension',                    'prescription': '1× to failure'},
                    {'name': 'Hip Abduction',                     'prescription': '1× to failure'},
                    {'name': 'Uphill Treadmill',                  'prescription': '5–10 min', 'optional': True},
                ],
            },
            {
                'label': 'Day 6: Arms & Delts + Core',
                'avg_time': '45–55 min',
                'rest': False,
                'exercises': [
                    {'name': 'Hanging Leg Raises',                   'prescription': '2× to failure'},
                    {'name': 'Preacher Curl',                        'prescription': '1× to failure'},
                    {'name': 'EZ Bar Skull Crusher',                 'prescription': '1× to failure'},
                    {'name': 'Lateral Raises',                       'prescription': '1× dropset to failure'},
                    {'name': 'Reverse Pec Deck',                     'prescription': '1× to failure'},
                    {'name': 'Dumbbell Shrugs',                      'prescription': '2× to failure'},
                    {'name': 'Reverse Neck Curl',                    'prescription': '3× to failure'},
                    {'name': 'Reverse Grip Barbell Wrist Curl',      'prescription': '1× dropset to failure'},
                ],
            },
            {
                'label': 'Day 7: Rest',
                'avg_time': '',
                'rest': True,
                'exercises': [],
            },
        ],
    },
    {
        'id': 'pplu-4day',
        'name': 'Push / Pull / Legs / Upper – 4x per week',
        'description': (
            'A balanced 4-day split rotating Push, Pull, Legs, and a full Upper-body day. '
            'Two rest days keep recovery solid while maintaining high enough frequency '
            'to drive consistent progress across all muscle groups.'
        ),
        'days': [
            {
                'label': 'Day 1: Push + Core',
                'avg_time': '~1h 5min',
                'rest': False,
                'exercises': [
                    {'name': 'Pec Deck',                              'prescription': '3×10'},
                    {'name': 'Bench Press',                           'prescription': '2×10'},
                    {'name': 'Seated Shoulder Press',                 'prescription': '2×10'},
                    {'name': 'Cable Lateral Raises',                  'prescription': '3×10'},
                    {'name': 'EZ Bar Skull Crushers',                 'prescription': '3×10'},
                    {'name': 'Lying Leg Raises',                      'prescription': '3×10'},
                ],
            },
            {
                'label': 'Day 2: Pull',
                'avg_time': '55min–1h',
                'rest': False,
                'exercises': [
                    {'name': 'Close-Grip Lat Pulldown',               'prescription': '3×10'},
                    {'name': 'Seated Machine Row',                    'prescription': '2×10'},
                    {'name': 'Reverse Cable/Machine Flyes',           'prescription': '2×10'},
                    {'name': 'Preacher Curls',                        'prescription': '2×10'},
                    {'name': 'Dumbbell Curls',                        'prescription': '2×10'},
                    {'name': 'Reverse Barbell Wrist Curl',            'prescription': '3×10'},
                ],
            },
            {
                'label': 'Day 3: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
            {
                'label': 'Day 4: Legs + Core',
                'avg_time': '1h 5min–1h 15min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Leg Curls',                      'prescription': '4×10'},
                    {'name': 'Walking Dumbbell Lunges',               'prescription': '2×10'},
                    {'name': 'Back Extensions',                       'prescription': '2×10'},
                    {'name': 'Leg Extensions',                        'prescription': '3×10'},
                    {'name': 'Hip Abductions',                        'prescription': '3×10'},
                    {'name': 'Smith Machine Standing Calf Raises',    'prescription': '2×10'},
                    {'name': 'Abdominal Crunch Machine',              'prescription': '3×10'},
                ],
            },
            {
                'label': 'Day 5: Upper Body',
                'avg_time': '~1h 15min',
                'rest': False,
                'exercises': [
                    {'name': 'Smith Machine Incline Bench Press',     'prescription': '3×10'},
                    {'name': 'Pec Deck',                              'prescription': '2×10'},
                    {'name': 'Close-Grip Lat Pulldown',               'prescription': '3×10'},
                    {'name': 'Seated Machine/Cable Row',              'prescription': '2×10'},
                    {'name': 'Dumbbell Lateral Raises',               'prescription': '3×10'},
                    {'name': 'Overhead Triceps Extensions',           'prescription': '3×10'},
                    {'name': 'Incline Dumbbell Curl',                 'prescription': '3×10'},
                ],
            },
            {
                'label': 'Day 6: Rest',
                'avg_time': 'varies',
                'rest': True,
                'exercises': [
                    {'name': 'Light Cardio + Flexibility Leg Exercises', 'prescription': ''},
                    {'name': 'Optional: Light Leg Day or Sprinting',     'prescription': '', 'optional': True},
                ],
            },
            {
                'label': 'Day 7: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
        ],
    },
    {
        'id': 'boxing-conditioning',
        'name': 'Boxing & Conditioning – 4x per week',
        'description': (
            'Fun boxing & sprinting routine focused on functional strength and conditioning. '
            'Combines bag work, technical drills, and sprint sessions with a dedicated '
            'leg day and an upper-body day.'
        ),
        'days': [
            {
                'label': 'Day 1: Boxing Routines + Core',
                'avg_time': '~1h 5min',
                'rest': False,
                'exercises': [
                    {'name': 'Jumping Rope',                          'prescription': '3×1 min'},
                    {'name': 'Freestyle Boxing Drills',               'prescription': '3×4 min'},
                    {'name': 'Specialized Boxing Drills',             'prescription': '2×2 min'},
                    {'name': 'Dumbbell Lateral Raises',               'prescription': '3×10'},
                    {'name': 'Push-ups',                              'prescription': '3×13'},
                    {'name': 'Lying Leg Raises',                      'prescription': '3×10'},
                    {'name': 'Russian Twists',                        'prescription': '2×10'},
                ],
            },
            {
                'label': 'Day 2: Leg Day',
                'avg_time': '~1h 10min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Leg Curls',                      'prescription': '4×10'},
                    {'name': 'Walking Dumbbell Lunges',               'prescription': '2×10'},
                    {'name': 'Back Extensions',                       'prescription': '2×10'},
                    {'name': 'Hip Abductions',                        'prescription': '2×12'},
                    {'name': 'Leg Extensions',                        'prescription': '3×10'},
                    {'name': 'Smith Machine Calf Raises',             'prescription': '3×15'},
                ],
            },
            {
                'label': 'Day 3: Core',
                'avg_time': '15–25 min',
                'rest': False,
                'exercises': [
                    {'name': 'Lying Leg Raises',                      'prescription': '2×10'},
                    {'name': 'Russian Twists',                        'prescription': '2×10'},
                    {'name': 'Starfish Crunches',                     'prescription': '2×10'},
                ],
            },
            {
                'label': 'Day 4: Upper Body (Back-focused)',
                'avg_time': '1h 15min–1h 30min',
                'rest': False,
                'exercises': [
                    {'name': 'Smith Machine Incline Bench Press',         'prescription': '4×10'},
                    {'name': 'Pull-ups',                                  'prescription': '2×10'},
                    {'name': 'Seated Machine Row',                        'prescription': '3×10'},
                    {'name': 'Dumbbell Lateral Raises',                   'prescription': '4×10'},
                    {'name': 'Incline Dumbbell Curls',                    'prescription': '2×10'},
                    {'name': 'Preacher Curls',                            'prescription': '2×10'},
                    {'name': 'EZ Bar Skull Crushers',                     'prescription': '2×10'},
                    {'name': 'Bodyweight Dips',                           'prescription': '2× to failure'},
                    {'name': 'Standing Reversed Barbell Wrist Curls',     'prescription': '2× to failure'},
                ],
            },
            {
                'label': 'Day 5: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
            {
                'label': 'Day 6: Sprinting Routines',
                'avg_time': '45min–1h 10min',
                'rest': False,
                'exercises': [
                    {'name': 'Jumping Rope',                              'prescription': '2×2 min'},
                    {'name': 'Walking Lunges with Twist',                 'prescription': '1 min'},
                    {'name': 'Leg Swings (front-to-back + side-to-side)', 'prescription': '30 sec/leg'},
                    {'name': 'Deep Squats (warmup)',                      'prescription': 'a few reps'},
                    {'name': 'Jumping Jacks',                             'prescription': '1×1 min'},
                    {'name': 'Warm-up Sprint (non-all-out)',              'prescription': '1×'},
                    {'name': 'All-out Sprints',                           'prescription': '6×40 m (rest 1–2 min between)'},
                    {'name': 'Lying Leg Raises (finisher)',               'prescription': '3×10', 'optional': True},
                    {'name': 'Russian Twists (finisher)',                 'prescription': '2×10', 'optional': True},
                    {'name': 'Nordic Curls (finisher)',                   'prescription': '3×10', 'optional': True},
                ],
            },
            {
                'label': 'Day 7: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
        ],
    },
    {
        'id': 'upper-lower-async',
        'name': 'Upper / Lower – Asynchronous 4–3x per week',
        'description': (
            'One of the best routines for consistent flow and PR setting. '
            'Alternates upper and lower days with rest in between, running '
            'asynchronously so the split repeats every 4 days rather than on a fixed weekly schedule.'
        ),
        'days': [
            {
                'label': 'Day 1: Upper Body',
                'avg_time': '~1h 20min',
                'rest': False,
                'exercises': [
                    {'name': 'Smith Machine Incline Bench Press',     'prescription': '2×10'},
                    {'name': 'Pec Deck',                              'prescription': '2×10'},
                    {'name': 'Close-Grip Lat Pulldown',               'prescription': '2×10'},
                    {'name': 'Seated Machine/Cable Row',              'prescription': '3×10'},
                    {'name': 'Dumbbell Lateral Raises',               'prescription': '3×10'},
                    {'name': 'Machine Shoulder Press',                'prescription': '2×10'},
                    {'name': 'Tricep Pushdown with Bar',              'prescription': '4×10'},
                    {'name': 'Barbell Curl',                          'prescription': '3×10'},
                    {'name': 'Barbell Wrist Curl',                    'prescription': '2×10'},
                ],
            },
            {
                'label': 'Day 2: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
            {
                'label': 'Day 3: Lower Body + Core',
                'avg_time': '~1h 5min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Leg Curl',                       'prescription': '3×10'},
                    {'name': 'Leg Press',                             'prescription': '3×10'},
                    {'name': 'Back Extension',                        'prescription': '2×10'},
                    {'name': 'Leg Extension',                         'prescription': '3×10'},
                    {'name': 'Leg Press (Calves Stance)',             'prescription': '3×10'},
                    {'name': 'Russian Twists',                        'prescription': '2×10'},
                    {'name': 'Lying Leg Raises',                      'prescription': '2×10'},
                ],
            },
            {
                'label': 'Day 4: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
        ],
    },
    {
        'id': 'arash-faves',
        'name': 'Arash Faves – Asynchronous 4–3x per week',
        'description': (
            'Emphasises my favourite muscle groups — back, chest, arms, and shoulders — '
            'with a dedicated leg day thrown in. Runs asynchronously so every 5-day block '
            'repeats regardless of the calendar week.'
        ),
        'days': [
            {
                'label': 'Day 1: Back & Chest + Core',
                'avg_time': '~1h',
                'rest': False,
                'exercises': [
                    {'name': 'Pec Deck',                              'prescription': '2×10'},
                    {'name': 'Incline Dumbbell Press',                'prescription': '2×10'},
                    {'name': 'Pull-ups',                              'prescription': '2×10'},
                    {'name': 'Seated Machine Row',                    'prescription': '3×10'},
                    {'name': 'Reverse Cable/Machine Flyes',           'prescription': '2×10'},
                    {'name': 'Hanging Leg Raises',                    'prescription': '2×10'},
                    {'name': 'Lying Leg Raises',                      'prescription': '2×10'},
                ],
            },
            {
                'label': 'Day 2: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
            {
                'label': 'Day 3: Arms & Shoulders',
                'avg_time': '1h 15min–1h 20min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Machine Shoulder Press',         'prescription': '2×10'},
                    {'name': 'Cable Lateral Raises',                  'prescription': '3×10'},
                    {'name': 'Incline Dumbbell Curl',                 'prescription': '2×10'},
                    {'name': 'Hammer Curl',                           'prescription': '2×10'},
                    {'name': 'Overhead Cable Triceps Extension',      'prescription': '2×10'},
                    {'name': 'Tricep Pushdown with Bar',              'prescription': '2×10'},
                    {'name': 'Barbell Wrist Curl',                    'prescription': '2×20'},
                ],
            },
            {
                'label': 'Day 4: Leg Day + Core',
                'avg_time': '~1h 15min',
                'rest': False,
                'exercises': [
                    {'name': 'Seated Leg Curl',                       'prescription': '2×10'},
                    {'name': 'Barbell Back Squat',                    'prescription': '3×10'},
                    {'name': 'Back Extension',                        'prescription': '2×10'},
                    {'name': 'Leg Extension',                         'prescription': '3×10'},
                    {'name': 'Standing Calf Raises',                  'prescription': '2×15'},
                    {'name': 'Lying Leg Raises',                      'prescription': '3×10'},
                ],
            },
            {
                'label': 'Day 5: Rest',
                'avg_time': '20–30 min',
                'rest': True,
                'exercises': [
                    {'name': 'Neck + Face Exercises', 'prescription': ''},
                ],
            },
        ],
    },
]


@app.route('/programs')
@login_required
def programs():
    """Workout programs page – pre-rendered from WORKOUT_PROGRAMS, no DB needed."""
    return render_template('programs.html', programs=WORKOUT_PROGRAMS)


@app.route('/nutrition')
@login_required
def nutrition():
    """Main nutrition / protein tracking page."""
    today = now_amsterdam().date()
    today_start = datetime(today.year, today.month, today.day)
    today_end = today_start + timedelta(days=1)

    today_logs = ProteinLog.query.filter(
        ProteinLog.user_id == current_user.id,
        ProteinLog.logged_at >= today_start,
        ProteinLog.logged_at < today_end
    ).order_by(ProteinLog.logged_at.desc()).all()

    today_total_g = sum(log.protein_g for log in today_logs)
    protein_target = 140
    progress_pct = min(today_total_g / protein_target * 100, 100)

    presets = FoodPreset.query.filter_by(user_id=current_user.id).order_by(FoodPreset.name).all()

    # Weekly summary: last 7 days grouped by date
    week_start = datetime(today.year, today.month, today.day) - timedelta(days=6)
    week_logs = ProteinLog.query.filter(
        ProteinLog.user_id == current_user.id,
        ProteinLog.logged_at >= week_start
    ).all()

    weekly_totals = defaultdict(float)
    for log in week_logs:
        day = log.logged_at.date()
        weekly_totals[day] += log.protein_g

    weekly_summary = []
    for i in range(7):
        day = today - timedelta(days=6 - i)
        weekly_summary.append({'date': day, 'total_g': round(weekly_totals.get(day, 0), 1)})

    # 30-day average: mean daily protein across the days that actually have logs
    month_start = datetime(today.year, today.month, today.day) - timedelta(days=29)
    month_logs = ProteinLog.query.filter(
        ProteinLog.user_id == current_user.id,
        ProteinLog.logged_at >= month_start
    ).all()

    monthly_totals = defaultdict(float)
    for log in month_logs:
        monthly_totals[log.logged_at.date()] += log.protein_g

    days_logged_30 = len(monthly_totals)
    if days_logged_30:
        avg_protein_30d = round(sum(monthly_totals.values()) / days_logged_30, 1)
    else:
        avg_protein_30d = 0.0

    return render_template(
        'nutrition.html',
        today_logs=today_logs,
        today_total_g=round(today_total_g, 1),
        progress_pct=round(progress_pct, 1),
        presets=presets,
        weekly_summary=weekly_summary,
        protein_target=protein_target,
        avg_protein_30d=avg_protein_30d,
        days_logged_30=days_logged_30
    )


@app.route('/nutrition/log', methods=['POST'])
@login_required
def nutrition_log():
    """Log a protein entry."""
    food_name = request.form.get('food_name', '').strip()
    protein_g_str = request.form.get('protein_g', '').strip()
    preset_id_str = request.form.get('preset_id', '').strip()

    if not food_name:
        flash('Food name is required.', 'error')
        return redirect(url_for('nutrition'))
    if len(food_name) > 100:
        flash('Food name must be 100 characters or fewer.', 'error')
        return redirect(url_for('nutrition'))

    try:
        protein_g = float(protein_g_str)
    except (ValueError, TypeError):
        flash('Please enter a valid protein amount.', 'error')
        return redirect(url_for('nutrition'))

    if not (1 <= protein_g <= 300):
        flash('Protein amount must be between 1 and 300 grams.', 'error')
        return redirect(url_for('nutrition'))

    preset_id = None
    if preset_id_str:
        try:
            preset_id = int(preset_id_str)
        except (ValueError, TypeError):
            preset_id = None

    try:
        entry = ProteinLog(
            user_id=current_user.id,
            food_name=food_name,
            protein_g=protein_g,
            preset_id=preset_id
        )
        db.session.add(entry)
        db.session.commit()
        flash(f'Logged {protein_g}g protein from {food_name}.', 'success')
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Error logging protein: {str(e)}')
        flash('Error saving protein entry.', 'error')

    return redirect(url_for('nutrition'))


@app.route('/nutrition/presets/add', methods=['POST'])
@login_required
def nutrition_preset_add():
    """Add a food preset."""
    name = request.form.get('name', '').strip()
    protein_str = request.form.get('protein_per_serving', '').strip()
    serving_unit = request.form.get('serving_unit', '').strip() or None

    if not name:
        flash('Preset name is required.', 'error')
        return redirect(url_for('nutrition'))

    try:
        protein_per_serving = float(protein_str)
    except (ValueError, TypeError):
        flash('Please enter a valid protein amount per serving.', 'error')
        return redirect(url_for('nutrition'))

    if not (1 <= protein_per_serving <= 300):
        flash('Protein per serving must be between 1 and 300 grams.', 'error')
        return redirect(url_for('nutrition'))

    existing = FoodPreset.query.filter_by(user_id=current_user.id, name=name).first()
    if existing:
        flash(f'A preset named "{name}" already exists.', 'error')
        return redirect(url_for('nutrition'))

    try:
        preset = FoodPreset(
            user_id=current_user.id,
            name=name,
            protein_per_serving=protein_per_serving,
            serving_unit=serving_unit
        )
        db.session.add(preset)
        db.session.commit()
        flash(f'Preset "{name}" added.', 'success')
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Error adding preset: {str(e)}')
        flash('Error saving preset.', 'error')

    return redirect(url_for('nutrition'))


@app.route('/nutrition/presets/delete/<int:preset_id>', methods=['POST'])
@login_required
def nutrition_preset_delete(preset_id):
    """Delete a food preset."""
    preset = FoodPreset.query.filter_by(id=preset_id, user_id=current_user.id).first()
    if not preset:
        flash('Preset not found.', 'error')
        return redirect(url_for('nutrition'))

    try:
        db.session.delete(preset)
        db.session.commit()
        flash(f'Preset "{preset.name}" deleted.', 'success')
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Error deleting preset: {str(e)}')
        flash('Error deleting preset.', 'error')

    return redirect(url_for('nutrition'))


@app.route('/nutrition/log/delete/<int:log_id>', methods=['POST'])
@login_required
def nutrition_log_delete(log_id):
    """Delete a logged protein entry (today's entries only)."""
    entry = ProteinLog.query.filter_by(id=log_id, user_id=current_user.id).first()
    if not entry:
        flash('Log entry not found.', 'error')
        return redirect(url_for('nutrition'))

    today = now_amsterdam().date()
    if entry.logged_at.date() != today:
        flash('Only today\'s entries can be deleted.', 'error')
        return redirect(url_for('nutrition'))

    try:
        db.session.delete(entry)
        db.session.commit()
        flash('Entry deleted.', 'success')
    except SQLAlchemyError as e:
        db.session.rollback()
        app.logger.error(f'Error deleting protein log: {str(e)}')
        flash('Error deleting entry.', 'error')

    return redirect(url_for('nutrition'))


DISCIPLINE_HISTORY_PAGE_SIZE = 15


@app.route('/discipline')
@login_required
def discipline():
    """NoFap / NoPorn discipline tracker."""
    logs = StreakLog.query.filter_by(user_id=current_user.id).order_by(StreakLog.start_date.desc()).all()
    now = now_amsterdam()

    active = next((l for l in logs if l.end_date is None), None)

    if active:
        delta = now - active.start_date
        current_days = delta.days
        start_str = active.start_date.strftime('%d %b %Y, %H:%M')
    else:
        current_days = 0
        start_str = None

    milestones = [
        {'days': 1,   'name': 'First Blood',    'icon': '🩸'},
        {'days': 3,   'name': 'Three Days',      'icon': '🔥'},
        {'days': 7,   'name': 'One Week',         'icon': '⚡'},
        {'days': 14,  'name': 'Two Weeks',        'icon': '💪'},
        {'days': 30,  'name': 'The Month',        'icon': '🏆'},
        {'days': 60,  'name': 'Two Months',       'icon': '🎯'},
        {'days': 90,  'name': 'The Reboot',       'icon': '🧠'},
        {'days': 180, 'name': 'Half Year',        'icon': '🌟'},
        {'days': 365, 'name': 'Monk Mode',        'icon': '👑'},
    ]
    for m in milestones:
        m['unlocked'] = current_days >= m['days']

    benefits = [
        {'days': 1,   'text': 'Urge cycle begins to break'},
        {'days': 3,   'text': 'Dopamine receptors start resetting'},
        {'days': 7,   'text': 'Testosterone surge ~145%'},
        {'days': 14,  'text': 'Improved focus and mental clarity'},
        {'days': 30,  'text': 'Neurological rewiring deepens'},
        {'days': 60,  'text': 'Increased confidence and drive'},
        {'days': 90,  'text': 'Full dopamine reboot complete'},
        {'days': 180, 'text': 'New baseline — rewired for life'},
    ]
    for b in benefits:
        b['unlocked'] = current_days >= b['days']

    # Stats
    completed = [l for l in logs if l.end_date is not None]
    completed_days = [(l.end_date - l.start_date).days for l in completed]
    all_days = completed_days + ([current_days] if active else [])
    best_streak = max(all_days) if all_days else 0
    total_clean = sum(completed_days) + current_days
    total_attempts = len(logs)

    # Progress ring toward next milestone
    next_milestone = next((m for m in milestones if m['days'] > current_days), None)
    if next_milestone:
        idx = milestones.index(next_milestone)
        prev_days = milestones[idx - 1]['days'] if idx > 0 else 0
        span = next_milestone['days'] - prev_days
        progress_pct = round(min(100.0, (current_days - prev_days) / span * 100), 1)
    else:
        progress_pct = 100.0

    history_all = sorted(completed, key=lambda l: l.start_date, reverse=True)
    history = history_all[:DISCIPLINE_HISTORY_PAGE_SIZE]
    history_has_more = len(history_all) > len(history)

    return render_template('discipline.html',
        active=active,
        current_days=current_days,
        start_str=start_str,
        milestones=milestones,
        benefits=benefits,
        best_streak=best_streak,
        total_clean=total_clean,
        total_attempts=total_attempts,
        progress_pct=progress_pct,
        next_milestone=next_milestone,
        history=history,
        history_has_more=history_has_more,
        history_page_size=DISCIPLINE_HISTORY_PAGE_SIZE,
    )


@app.route('/discipline/history')
@login_required
def discipline_history():
    """Return a page of past attempts for the 'See more' button."""
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except (TypeError, ValueError):
        offset = 0
    limit = DISCIPLINE_HISTORY_PAGE_SIZE

    query = (StreakLog.query
             .filter(StreakLog.user_id == current_user.id,
                     StreakLog.end_date.isnot(None))
             .order_by(StreakLog.start_date.desc()))
    rows = query.offset(offset).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    return jsonify({
        'entries': [{
            'id': s.id,
            'start': s.start_date.strftime('%d %b %Y'),
            'end': s.end_date.strftime('%d %b %Y'),
            'days': (s.end_date - s.start_date).days,
            'note': s.relapse_note or '',
            'delete_url': url_for('discipline_delete', streak_id=s.id),
        } for s in rows],
        'has_more': has_more,
        'next_offset': offset + len(rows),
    })


@app.route('/discipline/start', methods=['POST'])
@login_required
def discipline_start():
    """Start a new streak when none is active."""
    active = StreakLog.query.filter_by(user_id=current_user.id, end_date=None).first()
    if not active:
        db.session.add(StreakLog(user_id=current_user.id, start_date=now_amsterdam()))
        db.session.commit()
        flash('Streak started. Stay strong.', 'success')
    return redirect(url_for('discipline'))


@app.route('/discipline/relapse', methods=['POST'])
@login_required
def discipline_relapse():
    """Close current streak and start a new one."""
    note = request.form.get('note', '').strip() or None
    now = now_amsterdam()
    active = StreakLog.query.filter_by(user_id=current_user.id, end_date=None).first()
    if active:
        active.end_date = now
        active.relapse_note = note
    db.session.add(StreakLog(user_id=current_user.id, start_date=now))
    db.session.commit()
    flash('Logged. Reset and keep going.', 'warning')
    return redirect(url_for('discipline'))


@app.route('/discipline/delete/<int:streak_id>', methods=['POST'])
@login_required
def discipline_delete(streak_id):
    """Delete a past streak record."""
    streak = StreakLog.query.filter_by(id=streak_id, user_id=current_user.id).first()
    if streak:
        db.session.delete(streak)
        db.session.commit()
        flash('Record deleted.', 'success')
    return redirect(url_for('discipline'))


JOURNAL_PAGE_SIZE = 10


def _journal_query(q=None):
    """Base query for the current user's entries, newest first, optionally searched."""
    query = JournalEntry.query.filter(JournalEntry.user_id == current_user.id)
    if q:
        pattern = f'%{q}%'
        query = query.filter(db.or_(JournalEntry.content.ilike(pattern),
                                    JournalEntry.title.ilike(pattern)))
    return query.order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())


def _journal_payload(entry):
    return {
        'id': entry.id,
        'title': entry.title or '',
        'content': entry.content,
        'mood': entry.mood,
        'date': entry.entry_date.strftime('%d %b %Y'),
        'time': entry.entry_date.strftime('%H:%M'),
        'delete_url': url_for('journal_delete', entry_id=entry.id),
    }


@app.route('/journal')
@login_required
def journal():
    """Free-text journal. Entries are append-only - write once, read or delete after."""
    q = request.args.get('q', '').strip()

    rows = _journal_query(q).limit(JOURNAL_PAGE_SIZE + 1).all()
    has_more = len(rows) > JOURNAL_PAGE_SIZE
    entries = rows[:JOURNAL_PAGE_SIZE]

    total_entries = _journal_query().count()

    # Averaged in SQL - pulling every entry back just to average the mood would
    # drag the whole journal (content included) into memory on each page load.
    mood_avg = db.session.query(db.func.avg(JournalEntry.mood)).filter(
        JournalEntry.user_id == current_user.id,
        JournalEntry.mood.isnot(None)
    ).scalar()
    avg_mood = round(float(mood_avg), 1) if mood_avg is not None else None

    # Distinct days written on, so sporadic journalling still shows something useful.
    days_written = db.session.query(
        db.func.count(db.distinct(db.func.date(JournalEntry.entry_date)))
    ).filter(JournalEntry.user_id == current_user.id).scalar() or 0

    last_entry_date = _journal_query().with_entities(JournalEntry.entry_date).first()
    days_since_last = (now_amsterdam() - last_entry_date[0]).days if last_entry_date else None

    return render_template('journal.html',
        entries=entries,
        has_more=has_more,
        page_size=JOURNAL_PAGE_SIZE,
        q=q,
        total_entries=total_entries,
        avg_mood=avg_mood,
        days_written=days_written,
        days_since_last=days_since_last,
        now=now_amsterdam(),
    )


@app.route('/journal/entries')
@login_required
def journal_entries():
    """Return a page of entries for the 'Load more' button."""
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except (TypeError, ValueError):
        offset = 0
    q = request.args.get('q', '').strip()

    rows = _journal_query(q).offset(offset).limit(JOURNAL_PAGE_SIZE + 1).all()
    has_more = len(rows) > JOURNAL_PAGE_SIZE
    rows = rows[:JOURNAL_PAGE_SIZE]

    return jsonify({
        'entries': [_journal_payload(e) for e in rows],
        'has_more': has_more,
        'next_offset': offset + len(rows),
    })


@app.route('/journal/add', methods=['POST'])
@login_required
def journal_add():
    """Save a new entry. Multiple entries per day are fine."""
    content = request.form.get('content', '').strip()
    if not content:
        flash('Nothing to save - the entry was empty.', 'error')
        return redirect(url_for('journal'))

    title = request.form.get('title', '').strip() or None

    mood = None
    raw_mood = request.form.get('mood', '').strip()
    if raw_mood:
        try:
            mood = int(raw_mood)
        except ValueError:
            mood = None
        else:
            if not 1 <= mood <= 10:
                mood = None

    # Back-date to a chosen day, keeping the current clock time so several
    # entries on the same day still sort in the order they were written.
    entry_date = now_amsterdam()
    raw_date = request.form.get('entry_date', '').strip()
    if raw_date:
        try:
            chosen = datetime.strptime(raw_date, '%Y-%m-%d')
        except ValueError:
            pass
        else:
            entry_date = chosen.replace(hour=entry_date.hour, minute=entry_date.minute,
                                        second=entry_date.second)

    db.session.add(JournalEntry(
        user_id=current_user.id,
        title=title,
        content=content,
        mood=mood,
        entry_date=entry_date,
    ))
    db.session.commit()
    flash('Entry saved.', 'success')
    return redirect(url_for('journal'))


@app.route('/journal/delete/<int:entry_id>', methods=['POST'])
@login_required
def journal_delete(entry_id):
    """Delete an entry. Append-only means no editing, but a mistake can be removed."""
    entry = JournalEntry.query.filter_by(id=entry_id, user_id=current_user.id).first()
    if entry:
        db.session.delete(entry)
        db.session.commit()
        flash('Entry deleted.', 'success')
    return redirect(url_for('journal'))


@app.route('/export/workout-logs')
@login_required
def export_workout_logs():
    """Export comprehensive workout log as CSV (denormalized - one row per set)"""
    # Query all workout logs for current user with related data
    logs = db.session.query(
        WorkoutSession.id.label('session_id'),
        WorkoutSession.start_time.label('session_date'),
        WorkoutSession.duration_minutes,
        Exercise.name.label('exercise_name'),
        WorkoutLog.set_number,
        WorkoutLog.reps,
        WorkoutLog.weight,
        WorkoutLog.bodyweight_kg,
        WorkoutLog.calories,
        WorkoutLog.time_minutes,
        WorkoutLog.set_type
    ).join(
        WorkoutLog, WorkoutSession.id == WorkoutLog.session_id
    ).join(
        Exercise, WorkoutLog.exercise_id == Exercise.id
    ).filter(
        WorkoutSession.user_id == current_user.id
    ).order_by(
        WorkoutSession.start_time.desc(), WorkoutLog.id
    ).all()
    
    # Create CSV in memory
    si = StringIO()
    writer = csv.writer(si)
    
    # Write header
    writer.writerow([
        'session_id', 'session_date', 'session_duration_minutes', 
        'exercise_name', 'set_number', 'reps', 'weight', 'bodyweight_kg', 'calories', 'time_minutes', 'set_type'
    ])
    
    # Write data rows
    for log in logs:
        writer.writerow([
            log.session_id,
            log.session_date.strftime('%Y-%m-%d %H:%M:%S') if log.session_date else '',
            log.duration_minutes if log.duration_minutes else '',
            log.exercise_name,
            log.set_number,
            log.reps if log.reps is not None else '',
            log.weight if log.weight is not None else '',
            log.bodyweight_kg if log.bodyweight_kg is not None else '',
            log.calories if log.calories is not None else '',
            log.time_minutes if log.time_minutes is not None else '',
            log.set_type
        ])
    
    # Prepare response
    output = si.getvalue()
    si.close()
    
    return Response(
        output,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=workout_logs_{now_amsterdam().strftime("%Y%m%d")}.csv'}
    )

@app.route('/export/weight-logs')
@login_required
def export_weight_logs():
    """Export weight tracker data as CSV"""
    weight_logs = WeightLog.query.filter_by(user_id=current_user.id).order_by(WeightLog.logged_at).all()
    
    # Create CSV in memory
    si = StringIO()
    writer = csv.writer(si)
    
    # Write header
    writer.writerow(['log_date', 'weight', 'body_fat_percentage', 'visceral_fat', 'notes'])
    
    # Write data rows
    for log in weight_logs:
        writer.writerow([
            log.logged_at.strftime('%Y-%m-%d %H:%M:%S') if log.logged_at else '',
            log.weight,
            log.body_fat_percentage if log.body_fat_percentage else '',
            log.visceral_fat if log.visceral_fat else '',
            log.notes if log.notes else ''
        ])
    
    # Prepare response
    output = si.getvalue()
    si.close()
    
    return Response(
        output,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=weight_logs_{now_amsterdam().strftime("%Y%m%d")}.csv'}
    )

@app.route('/export/personal-records')
@login_required
def export_personal_records():
    """Export personal records as CSV"""
    prs = db.session.query(
        Exercise.name.label('exercise_name'),
        PersonalRecord.weight,
        PersonalRecord.reps,
        PersonalRecord.calories,
        PersonalRecord.time_minutes,
        PersonalRecord.achieved_at
    ).join(
        Exercise, PersonalRecord.exercise_id == Exercise.id
    ).filter(
        PersonalRecord.user_id == current_user.id
    ).order_by(
        PersonalRecord.achieved_at.desc()
    ).all()
    
    # Create CSV in memory
    si = StringIO()
    writer = csv.writer(si)
    
    # Write header
    writer.writerow(['exercise_name', 'weight', 'reps', 'calories', 'time_minutes', 'achieved_date'])
    
    # Write data rows
    for pr in prs:
        writer.writerow([
            pr.exercise_name,
            pr.weight,
            pr.reps,
            pr.calories,
            pr.time_minutes,
            pr.achieved_at.strftime('%Y-%m-%d %H:%M:%S')
        ])
    
    # Prepare response
    output = si.getvalue()
    si.close()
    
    return Response(
        output,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=personal_records_{now_amsterdam().strftime("%Y%m%d")}.csv'}
    )

@app.route('/export/bloodwork-logs')
@login_required
def export_bloodwork_logs():
    """Export bloodwork data as CSV"""
    bloodwork_logs = BloodworkLog.query.filter_by(user_id=current_user.id).order_by(BloodworkLog.test_date).all()
    
    # Create CSV in memory
    si = StringIO()
    writer = csv.writer(si)
    
    # Write header
    writer.writerow([
        'test_date', 'testosterone_total', 'testosterone_free', 'shbg', 
        'oestradiol', 'prolactin', 'hba1c', 'glucose_fasting', 
        'insulin_fasting', 'homa_index', 'notes'
    ])
    
    # Write data rows
    for log in bloodwork_logs:
        writer.writerow([
            log.test_date.strftime('%Y-%m-%d %H:%M:%S'),
            log.testosterone_total if log.testosterone_total else '',
            log.testosterone_free if log.testosterone_free else '',
            log.shbg if log.shbg else '',
            log.oestradiol if log.oestradiol else '',
            log.prolactin if log.prolactin else '',
            log.hba1c if log.hba1c else '',
            log.glucose_fasting if log.glucose_fasting else '',
            log.insulin_fasting if log.insulin_fasting else '',
            log.homa_index if log.homa_index else '',
            log.notes if log.notes else ''
        ])
    
    # Prepare response
    output = si.getvalue()
    si.close()
    
    return Response(
        output,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=bloodwork_logs_{now_amsterdam().strftime("%Y%m%d")}.csv'}
    )


@app.route('/export/journal')
@login_required
def export_journal():
    """Export journal entries as CSV"""
    entries = (JournalEntry.query
               .filter_by(user_id=current_user.id)
               .order_by(JournalEntry.entry_date)
               .all())

    si = StringIO()
    writer = csv.writer(si)
    writer.writerow(['date', 'title', 'mood', 'content'])

    for entry in entries:
        writer.writerow([
            entry.entry_date.strftime('%Y-%m-%d %H:%M:%S'),
            entry.title or '',
            entry.mood if entry.mood is not None else '',
            entry.content,
        ])

    output = si.getvalue()
    si.close()

    return Response(
        output,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=journal_{now_amsterdam().strftime("%Y%m%d")}.csv'}
    )

@app.route('/export/protein-logs')
@login_required
def export_protein_logs():
    """Export protein log data as CSV"""
    logs = ProteinLog.query.filter_by(user_id=current_user.id).order_by(ProteinLog.logged_at.desc()).all()

    si = StringIO()
    writer = csv.writer(si)

    writer.writerow(['log_date', 'food_name', 'protein_g', 'preset_id'])

    for log in logs:
        writer.writerow([
            log.logged_at.strftime('%Y-%m-%d %H:%M:%S'),
            log.food_name,
            log.protein_g,
            log.preset_id if log.preset_id else ''
        ])

    output = si.getvalue()
    si.close()

    return Response(
        output,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=protein_logs_{now_amsterdam().strftime("%Y%m%d")}.csv'}
    )



#In your terminal:
# flask init-db          # Initialize database tables (creates tables if they don't exist)
# flask create-admin     # Create admin user
# flask migrate-schema   # Run schema migrations to add missing columns (preserves data)
# flask reset-db         # Drop and recreate all tables (WARNING: deletes all data!)

def _create_admin_user():
    """Helper function to create admin user."""
    username = os.getenv('ADMIN_USERNAME', 'admin')
    password = admin_password()
    if password is None:
        raise click.ClickException('Set ADMIN_PASSWORD before creating the admin user.')
    
    user = User(username=username, password=generate_password_hash(password))
    db.session.add(user)
    db.session.commit()
    return username

@app.cli.command()
def init_db():
    """Initialize the database."""
    db.create_all()
    print('Database initialized.')

@app.cli.command()
def create_admin():
    """Create admin user."""
    username = os.getenv('ADMIN_USERNAME', 'admin')
    
    user = User.query.filter_by(username=username).first()
    if user:
        print(f'User {username} already exists.')
        return
    
    username = _create_admin_user()
    print(f'Admin user created: {username}')



@app.cli.command()
def reset_db():
    """Drop all tables and recreate them. WARNING: This will delete all data!"""
    # This is destructive and unrecoverable, so require an explicit opt-in rather
    # than just printing a warning. Exiting non-zero means that if this ever ends
    # up in a deploy step by mistake, the deploy fails instead of wiping the data.
    if os.getenv('CONFIRM_RESET_DB', '').lower() != 'yes':
        print('Refusing to run: reset-db permanently deletes ALL data.')
        print('If you are sure, set CONFIRM_RESET_DB=yes for this command only:')
        print('    CONFIRM_RESET_DB=yes flask reset-db')
        raise SystemExit(1)

    # Resetting production is occasionally deliberate (early development, schema
    # churn), so it stays possible -- but behind a second, separate variable, so
    # it can never happen from a stray copy-paste of the command alone.
    if IS_PRODUCTION and os.getenv('CONFIRM_PRODUCTION_RESET', '').lower() != 'yes':
        print('Refusing to run against the PRODUCTION database.')
        print('This deletes all real training history, permanently.')
        print('Prefer "flask migrate-schema", which changes the schema and keeps data.')
        print('If you really mean to wipe production, set both variables:')
        print('    CONFIRM_RESET_DB=yes CONFIRM_PRODUCTION_RESET=yes flask reset-db')
        raise SystemExit(1)

    print('WARNING: This will delete ALL data in the database!')
    print('This command should only be used in testing/development.')

    # Drop all tables
    db.drop_all()
    print('All tables dropped.')
    
    # Recreate all tables with current schema
    db.create_all()
    print('All tables recreated with current schema.')
    
    # Recreate admin user
    username = _create_admin_user()
    print(f'Admin user recreated: {username}')
    print('Database reset complete!')

    # DO NOT put "flask reset-db" in Railway's pre-deploy step -- it drops every
    # table, so it would delete all real training history on each deploy. It is a
    # local development command only, which is why it now refuses to run against
    # production. Use "flask migrate-schema" for schema changes; it preserves data.

@app.cli.command()
def migrate_schema():
    """Run all necessary schema migrations to update the database."""
    print('Running schema migrations...')
    
    db_type = None  # Initialize for error handling
    
    try:
        # Determine database type
        db_type = db.engine.dialect.name
        
        # Get actual columns using raw SQL queries specific to each database type
        if db_type == 'sqlite':
            result = db.session.execute(text("PRAGMA table_info(exercises)")).fetchall()
            # PRAGMA table_info returns: (cid, name, type, notnull, dflt_value, pk)
            actual_columns = [row[1] for row in result]  # name is at index 1
        elif db_type == 'postgresql':
            result = db.session.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'exercises' ORDER BY ordinal_position"
            )).fetchall()
            actual_columns = [row[0] for row in result]
        else:
            # Fallback to inspector for other databases
            inspector = inspect(db.engine)
            if 'exercises' not in inspector.get_table_names():
                print('Exercises table does not exist. Creating all tables...')
                db.create_all()
                print('All tables created successfully.')
                return
            actual_columns = [col['name'] for col in inspector.get_columns('exercises')]
        
        print(f'Current columns in exercises table: {", ".join(actual_columns)}')
        
        # Add column(s) below if missing from the current schema.
        # NOTE: this is no longer wired into Railway's pre-deploy step -- that step
        # was removed on 2026-08-21 because it hung indefinitely without ever
        # finishing (the migration itself completed in under a second; the process
        # just never exited). Run this manually against the production DATABASE_URL
        # after any models.py change that adds a column or table.
        # For more complex migrations, add a script under \scripts and run it
        # directly against your database URL.

        # Migrate workout_logs table
        if db_type == 'sqlite':
            result = db.session.execute(text("PRAGMA table_info(workout_logs)")).fetchall()
            workout_log_columns = [row[1] for row in result]
        elif db_type == 'postgresql':
            result = db.session.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'workout_logs'"
            )).fetchall()
            workout_log_columns = [row[0] for row in result]
        else:
            inspector = inspect(db.engine)
            workout_log_columns = [col['name'] for col in inspector.get_columns('workout_logs')]

        if 'bodyweight_kg' not in workout_log_columns:
            db.session.execute(text(
                "ALTER TABLE workout_logs ADD COLUMN bodyweight_kg FLOAT DEFAULT NULL"
            ))
            db.session.commit()
            print('[OK] Added bodyweight_kg column to workout_logs')
        else:
            print('  bodyweight_kg already exists in workout_logs')

        # Create food_presets table if missing
        if db_type == 'postgresql':
            db.session.execute(text("""
                CREATE TABLE IF NOT EXISTS food_presets (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    name VARCHAR(100) NOT NULL,
                    protein_per_serving FLOAT NOT NULL,
                    serving_unit VARCHAR(50),
                    created_at TIMESTAMP
                )
            """))
            db.session.commit()
            print('[OK] Ensured food_presets table exists')
        else:
            db.session.execute(text("""
                CREATE TABLE IF NOT EXISTS food_presets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    name VARCHAR(100) NOT NULL,
                    protein_per_serving FLOAT NOT NULL,
                    serving_unit VARCHAR(50),
                    created_at TIMESTAMP
                )
            """))
            db.session.commit()
            print('[OK] Ensured food_presets table exists')

        # Create protein_logs table if missing
        if db_type == 'postgresql':
            db.session.execute(text("""
                CREATE TABLE IF NOT EXISTS protein_logs (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    food_name VARCHAR(100) NOT NULL,
                    protein_g FLOAT NOT NULL,
                    logged_at TIMESTAMP,
                    preset_id INTEGER REFERENCES food_presets(id)
                )
            """))
            db.session.commit()
            print('[OK] Ensured protein_logs table exists')
        else:
            db.session.execute(text("""
                CREATE TABLE IF NOT EXISTS protein_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    food_name VARCHAR(100) NOT NULL,
                    protein_g FLOAT NOT NULL,
                    logged_at TIMESTAMP,
                    preset_id INTEGER REFERENCES food_presets(id)
                )
            """))
            db.session.commit()
            print('[OK] Ensured protein_logs table exists')

    except Exception as e:
        db.session.rollback()
        db_info = f' ({db_type})' if db_type else ''
        print(f'\n[ERROR] Error during migration{db_info}: {e}')
        print('\nIf you continue to have issues, you may need to manually add the column')
        raise


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    # Only enable debug mode if explicitly set via environment variable
    debug_mode = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    app.run(debug=debug_mode)
