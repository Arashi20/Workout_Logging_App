"""Year-in-review ("Wrapped") statistics.

Everything is computed from data the app already stores (workout sessions and
their sets), so no new tables are needed. build_wrapped() returns a plain dict
that the wrapped.html template turns into story slides.
"""

from collections import Counter, defaultdict
from datetime import datetime

from sqlalchemy.orm import joinedload

from models import WorkoutLog, WorkoutSession

MONTH_NAMES = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
               'August', 'September', 'October', 'November', 'December']
WEEKDAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday',
                 'Saturday', 'Sunday']

# Heaviest first: the first one the yearly volume can lift at least once wins.
VOLUME_COMPARISONS = [
    (180000, 'blue whales', '🐋'),
    (6000, 'African elephants', '🐘'),
    (1500, 'cars', '🚗'),
    (500, 'grand pianos', '🎹'),
]

# An exercise counts as "the one that got away" if it was trained in at least
# this many sessions and then not touched for at least this many days.
GOT_AWAY_MIN_SESSIONS = 5
GOT_AWAY_MIN_GAP_DAYS = 42

# PR glow-up only looks at lifts trained in at least this many sessions, so a
# one-off attempt doesn't count as a "first" weight.
GLOW_UP_MIN_SESSIONS = 3
GLOW_UP_TOP_N = 3

FOCUS_LABELS = {
    'Push': 'Push Day Purist',
    'Pull': 'Back Builder',
    'Legs': 'Leg Day Loyalist',
    'Core': 'Core Crusader',
    'Compound': 'Compound King',
    'Cardio': 'Cardio Machine',
}


def default_wrapped_year(now):
    """Show last year's Wrapped in January, the current year otherwise."""
    return now.year - 1 if now.month == 1 else now.year


def _time_of_day(hour):
    """Return (emoji, adjective, description) for an hour of the day."""
    if hour < 9:
        return '🌅', 'Dawn', 'early bird'
    if hour < 12:
        return '☀️', 'Morning', 'morning grinder'
    if hour < 17:
        return '🌤️', 'Afternoon', 'afternoon lifter'
    if hour < 21:
        return '🌆', 'Evening', 'evening grinder'
    return '🌙', 'Night Shift', 'night owl'


def _lifting_style(avg_reps):
    """Return (label, description) from the average reps of working sets."""
    if avg_reps <= 6:
        return 'Powerhouse', 'heavy, low-rep sets'
    if avg_reps < 12:
        return 'Hypertrophy Hunter', 'the classic 6-12 rep range'
    return 'Pump Chaser', 'high-rep sets'


def _volume_comparison(total_kg):
    for kg, name, emoji in VOLUME_COMPARISONS:
        if total_kg >= kg:
            return {'count': round(total_kg / kg, 1), 'name': name, 'emoji': emoji}
    return None


def _set_load(log):
    """External load of a set; bodyweight exercises add the logged bodyweight."""
    return (log.bodyweight_kg or 0) + (log.weight or 0)


def build_wrapped(user_id, year, today):
    """Compute the year-in-review stats for one user.

    Returns None when there are no workouts logged in that year.
    `today` is a naive Amsterdam datetime; it decides how long an exercise has
    been "gone" when the year isn't over yet.
    """
    year_start = datetime(year, 1, 1)
    year_end = datetime(year + 1, 1, 1)

    sessions = WorkoutSession.query.filter(
        WorkoutSession.user_id == user_id,
        WorkoutSession.start_time >= year_start,
        WorkoutSession.start_time < year_end,
    ).order_by(WorkoutSession.start_time).all()

    logs = WorkoutLog.query.options(joinedload(WorkoutLog.exercise)).join(
        WorkoutSession, WorkoutLog.session_id == WorkoutSession.id
    ).filter(
        WorkoutSession.user_id == user_id,
        WorkoutSession.start_time >= year_start,
        WorkoutSession.start_time < year_end,
    ).all()

    # Sessions that were started but never got a set (cancelled or empty) don't count.
    sessions_with_sets = {log.session_id for log in logs}
    sessions = [s for s in sessions if s.id in sessions_with_sets]
    if not sessions:
        return None

    session_start = {s.id: s.start_time for s in sessions}
    working = [l for l in logs if l.set_type != 'warmup']
    strength = [l for l in working if not l.exercise.is_cardio and l.reps]

    # ---- Big numbers ------------------------------------------------------
    total_minutes = 0
    for s in sessions:
        if s.duration_minutes:
            total_minutes += s.duration_minutes
        elif s.end_time and s.end_time > s.start_time:
            total_minutes += (s.end_time - s.start_time).total_seconds() / 60
    total_volume = sum(_set_load(l) * l.reps for l in strength)
    total_reps = sum(l.reps for l in strength)
    cardio_minutes = sum(l.time_minutes or 0 for l in working if l.exercise.is_cardio)

    big_numbers = {
        'sessions': len(sessions),
        'hours': round(total_minutes / 60),
        'volume_kg': round(total_volume),
        'sets': len(working),
        'reps': total_reps,
        'cardio_minutes': round(cardio_minutes),
        'comparison': _volume_comparison(total_volume),
    }

    # ---- Per-exercise aggregation ----------------------------------------
    by_exercise = defaultdict(list)
    for log in working:
        by_exercise[log.exercise_id].append(log)

    exercise_stats = []
    for logs_for_ex in by_exercise.values():
        ex = logs_for_ex[0].exercise
        session_ids = {l.session_id for l in logs_for_ex}
        dates = sorted(session_start[sid] for sid in session_ids)
        exercise_stats.append({
            'exercise': ex,
            'sets': len(logs_for_ex),
            'reps': sum(l.reps or 0 for l in logs_for_ex),
            'sessions': len(session_ids),
            'first_date': dates[0],
            'last_date': dates[-1],
            'logs': logs_for_ex,
        })

    # ---- Most trained -------------------------------------------------------
    top = max(exercise_stats, key=lambda e: (e['sets'], e['sessions']))
    runners_up = sorted(
        (e for e in exercise_stats if e is not top),
        key=lambda e: (e['sets'], e['sessions']), reverse=True,
    )[:4]
    most_trained = {
        'name': top['exercise'].name,
        'sets': top['sets'],
        'sessions': top['sessions'],
        'reps': top['reps'],
        'runners_up': [{'name': e['exercise'].name, 'sets': e['sets']} for e in runners_up],
    }

    # ---- The one that got away ---------------------------------------------
    # Only exercises that were a real habit (several sessions) and then dropped.
    reference = min(today, year_end)
    got_away = None
    candidates = [
        e for e in exercise_stats
        if e['sessions'] >= GOT_AWAY_MIN_SESSIONS
        and (reference - e['last_date']).days >= GOT_AWAY_MIN_GAP_DAYS
    ]
    if candidates:
        pick = max(candidates, key=lambda e: (e['sessions'], e['last_date']))
        got_away = {
            'name': pick['exercise'].name,
            'sessions': pick['sessions'],
            'last_date': pick['last_date'],
            'days_since': (reference - pick['last_date']).days,
        }

    # ---- PR glow-up ------------------------------------------------------------
    glow_ups = []
    for e in exercise_stats:
        ex = e['exercise']
        if ex.is_cardio or ex.is_bodyweight or e['sessions'] < GLOW_UP_MIN_SESSIONS:
            continue
        top_per_session = defaultdict(float)
        for l in e['logs']:
            if l.weight and l.reps:
                top_per_session[l.session_id] = max(top_per_session[l.session_id], l.weight)
        if len(top_per_session) < GLOW_UP_MIN_SESSIONS:
            continue
        ordered = sorted(top_per_session.items(), key=lambda kv: session_start[kv[0]])
        first = ordered[0][1]
        best = max(top_per_session.values())
        if first > 0 and best > first:
            glow_ups.append({
                'name': ex.name,
                'first': first,
                'best': best,
                'gain_kg': round(best - first, 1),
                'gain_pct': round((best - first) / first * 100),
            })
    glow_ups.sort(key=lambda g: (g['gain_kg'], g['gain_pct']), reverse=True)
    glow_ups = glow_ups[:GLOW_UP_TOP_N]

    # ---- Top month ---------------------------------------------------------
    per_month = [0] * 12
    for s in sessions:
        per_month[s.start_time.month - 1] += 1
    best_month_idx = max(range(12), key=lambda i: per_month[i])
    month_max = max(per_month) or 1
    top_month = {
        'name': MONTH_NAMES[best_month_idx],
        'sessions': per_month[best_month_idx],
        'bars': [
            {'label': MONTH_NAMES[i][0], 'count': c,
             'pct': round(c / month_max * 100), 'top': i == best_month_idx}
            for i, c in enumerate(per_month)
        ],
    }

    # ---- Peak training time --------------------------------------------------
    hours = Counter(s.start_time.hour for s in sessions)
    peak_hour = max(hours, key=lambda h: (hours[h], -h))
    weekdays = Counter(s.start_time.weekday() for s in sessions)
    peak_weekday = max(weekdays, key=lambda d: (weekdays[d], -d))
    tod_emoji, tod_adj, tod_desc = _time_of_day(peak_hour)
    peak_time = {
        'hour': f'{peak_hour:02d}:00',
        'hour_share': round(hours[peak_hour] / len(sessions) * 100),
        'emoji': tod_emoji,
        'description': tod_desc,
        'weekday': WEEKDAY_NAMES[peak_weekday],
        'weekday_sessions': weekdays[peak_weekday],
    }

    # ---- Training personality ------------------------------------------------
    avg_reps = total_reps / len(strength) if strength else 0
    style, style_desc = _lifting_style(avg_reps) if strength else ('Cardio Machine', 'cardio')
    type_counts = Counter(l.exercise.exercise_type for l in working if l.exercise.exercise_type)
    focus = None
    if type_counts:
        focus_type, focus_sets = type_counts.most_common(1)[0]
        focus = {
            'type': focus_type,
            'label': FOCUS_LABELS.get(focus_type, f'{focus_type} Fan'),
            'share': round(focus_sets / sum(type_counts.values()) * 100),
        }
    span_days = max((sessions[-1].start_time - sessions[0].start_time).days, 7)
    per_week = round(len(sessions) / (span_days / 7), 1)
    avg_minutes = round(total_minutes / len(sessions)) if total_minutes else None

    personality = {
        'emoji': tod_emoji,
        'title': f'{tod_adj} {style}',
        'traits': [t for t in [
            f'You train like {"an" if tod_desc[0] in "aeiou" else "a"} {tod_desc}, mostly around {peak_time["hour"]}',
            f'Your average working set is {avg_reps:.1f} reps: {style_desc}' if strength else None,
            f'{focus["label"]}: {focus["share"]}% of your sets were {focus["type"]}' if focus else None,
            f'{per_week} sessions a week' + (f', {avg_minutes} min each' if avg_minutes else ''),
        ] if t],
    }

    return {
        'year': year,
        'big_numbers': big_numbers,
        'most_trained': most_trained,
        'got_away': got_away,
        'glow_ups': glow_ups,
        'top_month': top_month,
        'peak_time': peak_time,
        'personality': personality,
    }
