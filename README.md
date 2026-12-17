# Workout Logging App

## About This Project

I wanted to create a workout logging app for personal use so I could log my weekly workouts, gather the data, and eventually perform predictive analyses on it in the future.

This is a lightweight, mobile-optimized web application built with Flask that helps you track your fitness journey through workout logging, personal records, and body composition monitoring.

## Features

- **Workout Logging**: Track exercises, sets, reps, and weights in real-time
- **Personal Records (PRs)**: View all your personal records for each exercise
- **Weight Tracker**: Monitor body weight, body fat percentage, and visceral fat with visual graphs
- **Journal**: Free-text journal entries with an optional 1-10 mood rating, searchable and exportable (append-only - entries are written once, then read or deleted)
- **Wrapped**: A Spotify-Wrapped-style year in review (top exercise, PR glow-ups, top month, peak training hour, training personality) as tap-through story slides, opened from the home page
- **Secure Login**: Password-protected access to your personal data
- **Mobile-Optimized**: Responsive design that works great on mobile and desktop

## Setup

### Local Development

1. Clone the repository:
```bash
git clone https://github.com/Arashi20/Workout_Logging_App.git
cd Workout_Logging_App
```

2. Create a virtual environment and install dependencies:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt
```

3. Create a `.env` file based on `.env.example`:
```bash
cp .env.example .env
```

4. Edit `.env` with your configuration:
```
DATABASE_URL=sqlite:///workout.db  # For local development
SECRET_KEY=your-secret-key-here
ADMIN_USERNAME=your-username
ADMIN_PASSWORD=your-password
```

5. Initialize the database and create admin user:
```bash
flask init-db
flask create-admin
```

**Database Schema Updates**: If you make changes to the database models in `models.py` and need to update the schema, you have two options:

- **Recommended** - Preserve your data:
  ```bash
  flask migrate-schema
  ```
  This command automatically adds missing columns to your database while preserving all existing data.

- **Testing/Development only** - Fresh start:
  ```bash
  flask reset-db
  ```
  ⚠️ **WARNING**: This drops all tables and recreates them from scratch, **deleting all data**! Only use this during testing/development when you don't mind losing data.

6. Run the application:
```bash
python app.py
```

Visit `http://localhost:5000` in your browser.

## Railway Deployment

This application is designed to be easily deployed on Railway with PostgreSQL.

1. Create a new project on Railway
2. Add a PostgreSQL database to your project
3. Set environment variables in Railway:
   - `SECRET_KEY`: A random secret key
   - `ADMIN_USERNAME`: Your desired username
   - `ADMIN_PASSWORD`: Your desired password (required in production — without it no admin account is created)
   - `DATABASE_URL`: Automatically set by Railway PostgreSQL

4. Deploy from GitHub:
   - Connect your repository
   - Railway will automatically detect the Procfile and deploy

The database is automatically initialized on first startup. When the app starts, it will:
- Create all necessary database tables
- Create the admin user with the credentials you specified in the environment variables

### Updating Database Schema in Production

If you make changes to the database models and need to update the schema in production:

Note: *new tables* need no migration at all. `init_app()` runs `db.create_all()` on
every startup, so a newly added model's table is created automatically on the next
deploy. Only *new columns on existing tables* need the step below.

**Option 1 - Automatic Migration (RECOMMENDED)**:
Run this command in the Railway console to add new columns while preserving your data:
```bash
flask migrate-schema
```
This command will:
- Check your current database schema
- Add any missing columns or tables
- Preserve all your existing data
- Display what changes were made

**Option 2 - Reset Database (for testing only)**:
⚠️ **WARNING**: This will delete all data!
```bash
flask reset-db
```
This drops all tables and recreates them with the current schema. Only use this during initial testing when you don't have production data yet.

### Performance Optimization

The app includes several performance optimizations for production use:

- **Database Indexes**: Foreign key columns are automatically indexed to speed up queries
- **Connection Pooling**: Configured with optimal pool sizes for concurrent requests
- **Connection Recycling**: Connections are recycled every 5 minutes to prevent stale connections
- **Pre-ping**: Database connections are verified before use to catch connection issues early
- **Statement Timeout**: PostgreSQL queries have a 30-second timeout to prevent hanging queries

## Read-Only Connector for Chatbots (MCP)

The `mcp/` folder is a separate, **read-only** service that exposes the workout
history, weight, discipline, nutrition, steps, journal and PR data to Claude as a
custom connector (and to scripts as a REST API). Journal entries are exposed as
metadata and mood only - the entry text is returned solely when a request asks
for it explicitly. It deploys as its own Railway service pointing at that
folder and reads the same Postgres database as this app - it cannot write to it.

See [`mcp/README.md`](mcp/README.md) for the setup.

## Usage

1. Log in with your username and password
2. Start a workout session from the Workout tab
3. Add exercises with sets, reps, and weights
4. Finish the workout to save your session with total duration
5. View your personal records in the PRs tab
6. Create workout programs in the Programs tab
7. Track your weight and body composition in the Weight Tracker tab
8. Write journal entries in the Journal tab (best on a laptop; Ctrl/Cmd+Enter saves)

## Tech Stack

- **Backend**: Flask (Python)
- **Database**: PostgreSQL (production) / SQLite (development)
- **Frontend**: HTML, CSS, Vanilla JavaScript
- **Charts**: Chart.js
- **Deployment**: Railway 

## Example Screenshots

![Homepage](static/Homepage.png)

![Exercise Library](static/Exercises.png)

![Weight Tracker](static/Weight.png)

