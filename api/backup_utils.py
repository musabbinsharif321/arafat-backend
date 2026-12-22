import os
import sys
import gzip
import json
import logging
import tempfile
from datetime import datetime, date, timedelta
from decimal import Decimal
from pathlib import Path

logger = logging.getLogger("dokan_backup")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

SCOPES = ["https://www.googleapis.com/auth/drive"]

def json_serial(obj):
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, bytes):
        return obj.hex()
    raise TypeError(f"Type {type(obj)} not serializable")

def format_sql_value(val):
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float, Decimal)):
        return str(val)
    if isinstance(val, (datetime, date)):
        return f"'{val.isoformat()}'"
    if isinstance(val, (dict, list)):
        escaped = json.dumps(val, ensure_ascii=False).replace("'", "''")
        return f"'{escaped}'"
    if isinstance(val, str):
        escaped = val.replace("'", "''")
        return f"'{escaped}'"
    if isinstance(val, bytes):
        return f"E'\\\\x{val.hex()}'"
    escaped = str(val).replace("'", "''")
    return f"'{escaped}'"

def dump_postgres_database(output_file_path):
    """
    Dumps all public tables in PostgreSQL database directly using psycopg2
    and compresses output to .sql.gz
    """
    import psycopg2
    from psycopg2 import sql
    from django.conf import settings

    db_conf = settings.DATABASES["default"]
    db_name = db_conf.get("NAME")
    db_user = db_conf.get("USER")
    db_password = db_conf.get("PASSWORD")
    db_host = db_conf.get("HOST")
    db_port = db_conf.get("PORT")

    database_url = os.environ.get("DATABASE_URL", "").strip()

    logger.info(f"Connecting to PostgreSQL (host={db_host}, db={db_name})...")
    if database_url:
        conn = psycopg2.connect(database_url, connect_timeout=30)
    else:
        conn = psycopg2.connect(
            dbname=db_name,
            user=db_user,
            password=db_password,
            host=db_host or "localhost",
            port=db_port or 5432,
            connect_timeout=30
        )

    cur = conn.cursor()

    cur.execute("""
        SELECT table_name 
        FROM information_schema.tables 
        WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
        ORDER BY table_name;
    """)
    tables = [r[0] for r in cur.fetchall()]
    logger.info(f"Found {len(tables)} tables to backup.")

    with gzip.open(output_file_path, "wt", encoding="utf-8") as f_out:
        now_dt = datetime.now()
        f_out.write("-- ========================================================\n")
        f_out.write(f"-- Dokan ERP PostgreSQL Full Backup\n")
        f_out.write(f"-- Created At: {now_dt.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f_out.write(f"-- Total Tables: {len(tables)}\n")
        f_out.write("-- ========================================================\n\n")
        f_out.write("SET client_encoding = 'UTF8';\n")
        f_out.write("SET standard_conforming_strings = on;\n")
        f_out.write("SET session_replication_role = 'replica';\n\n")

        total_rows = 0
        for t in tables:
            cur.execute("""
                SELECT column_name, data_type, udt_name, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s
                ORDER BY ordinal_position;
            """, (t,))
            columns_info = cur.fetchall()
            col_names = [c[0] for c in columns_info]

            query = sql.SQL("SELECT * FROM {}").format(sql.Identifier(t))
            cur.execute(query)
            rows = cur.fetchall()
            total_rows += len(rows)

            f_out.write(f"\n-- --------------------------------------------------------\n")
            f_out.write(f"-- Table: {t} ({len(rows)} rows)\n")
            f_out.write(f"-- --------------------------------------------------------\n")

            col_defs = []
            for c in columns_info:
                c_name, c_type, c_udt, c_null, c_def = c
                type_str = c_udt.upper()
                if type_str == "VARCHAR":
                    type_str = "CHARACTER VARYING"
                null_str = "NOT NULL" if c_null == "NO" else ""
                def_str = f"DEFAULT {c_def}" if c_def else ""
                col_defs.append(f"    {sql.Identifier(c_name).as_string(conn)} {type_str} {null_str} {def_str}".strip())

            f_out.write(f"CREATE TABLE IF NOT EXISTS public.{sql.Identifier(t).as_string(conn)} (\n")
            f_out.write(",\n".join(col_defs))
            f_out.write("\n);\n")

            if rows:
                col_list_str = ", ".join([sql.Identifier(c).as_string(conn) for c in col_names])
                batch_size = 500
                for i in range(0, len(rows), batch_size):
                    batch = rows[i:i + batch_size]
                    val_rows = []
                    for r in batch:
                        formatted_vals = [format_sql_value(v) for v in r]
                        val_rows.append(f"({', '.join(formatted_vals)})")
                    insert_stmt = f"INSERT INTO public.{sql.Identifier(t).as_string(conn)} ({col_list_str}) VALUES\n" + ",\n".join(val_rows) + ";\n"
                    f_out.write(insert_stmt)

            if "id" in col_names:
                f_out.write(f"SELECT setval(pg_get_serial_sequence('public.{sql.Identifier(t).as_string(conn)}', 'id'), COALESCE((SELECT MAX(id) FROM public.{sql.Identifier(t).as_string(conn)}), 1), true) WHERE pg_get_serial_sequence('public.{sql.Identifier(t).as_string(conn)}', 'id') IS NOT NULL;\n")

        f_out.write("\n-- Re-enable normal constraints\nSET session_replication_role = 'origin';\n")

    cur.close()
    conn.close()
    logger.info(f"Database dump completed successfully: {total_rows} records backed up.")

def dump_sqlite_database(output_file_path):
    """Fallback for local SQLite database"""
    from django.conf import settings
    db_path = settings.DATABASES["default"]["NAME"]
    logger.info(f"Dumping SQLite database from {db_path}...")
    with open(db_path, "rb") as f_in:
        with gzip.open(output_file_path, "wb") as f_out:
            f_out.writelines(f_in)
    logger.info("SQLite database compressed and saved.")

def generate_database_backup(destination_dir=None):
    from django.conf import settings
    dest_dir = destination_dir or tempfile.gettempdir()
    os.makedirs(dest_dir, exist_ok=True)
    
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    backup_filename = f"dokan_db_backup_{timestamp}.sql.gz"
    backup_path = os.path.join(dest_dir, backup_filename)

    engine = settings.DATABASES["default"].get("ENGINE", "")
    if "postgresql" in engine or os.environ.get("DATABASE_URL"):
        dump_postgres_database(backup_path)
    else:
        dump_sqlite_database(backup_path)

    file_size_kb = os.path.getsize(backup_path) / 1024
    logger.info(f"Generated backup file: {backup_path} ({file_size_kb:.2f} KB)")
    return backup_path, backup_filename

def get_gdrive_service():
    """Builds and returns Google Drive API v3 service from credentials (OAuth2 Refresh Token or Service Account)"""
    from googleapiclient.discovery import build

    # 1. First priority: OAuth2 Refresh Token (Recommended for Personal Google Drive - no quota limitation)
    refresh_token = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    client_id = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()

    if refresh_token and client_id and client_secret:
        from google.oauth2.credentials import Credentials
        creds = Credentials(
            None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret
        )
        logger.info("Loaded Google Drive OAuth2 User Credentials with Refresh Token.")
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    # 2. Second priority: Service Account (For Google Workspace Shared Drives)
    from google.oauth2 import service_account
    sa_json_raw = os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    sa_file_path = os.environ.get("GDRIVE_SERVICE_ACCOUNT_FILE", "").strip()

    creds = None
    if sa_json_raw:
        try:
            info = json.loads(sa_json_raw)
            creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
            logger.info("Loaded Google Service Account from GDRIVE_SERVICE_ACCOUNT_JSON env var.")
        except Exception as e:
            logger.error(f"Failed to parse GDRIVE_SERVICE_ACCOUNT_JSON: {e}")
            raise
    elif sa_file_path and os.path.exists(sa_file_path):
        creds = service_account.Credentials.from_service_account_file(sa_file_path, scopes=SCOPES)
        logger.info(f"Loaded Google Service Account from file: {sa_file_path}")
    else:
        raise ValueError(
            "Neither GDRIVE_REFRESH_TOKEN nor Service Account credentials are set! "
            "Please provide credentials to enable Google Drive upload."
        )

    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    return service

def upload_to_gdrive(file_path, filename=None, folder_id=None):
    from googleapiclient.http import MediaFileUpload

    folder_id = folder_id or os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if not folder_id:
        raise ValueError("GDRIVE_FOLDER_ID is not configured in environment variables!")

    service = get_gdrive_service()
    fname = filename or os.path.basename(file_path)

    logger.info(f"Uploading '{fname}' to Google Drive folder '{folder_id}'...")

    file_metadata = {
        "name": fname,
        "parents": [folder_id]
    }
    media = MediaFileUpload(file_path, mimetype="application/gzip", resumable=True)
    
    file_obj = service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id, name, size, webViewLink"
    ).execute()

    logger.info(f"Google Drive upload successful! File ID: {file_obj.get('id')}, Size: {file_obj.get('size')} bytes")
    return file_obj

def prune_old_gdrive_backups(folder_id=None, retention_days=30):
    """Deletes backup files in Google Drive older than retention_days"""
    folder_id = folder_id or os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if not folder_id:
        return

    try:
        service = get_gdrive_service()
        cutoff_date = (datetime.now() - timedelta(days=retention_days)).isoformat()
        
        # Query files in folder with matching prefix created before cutoff_date
        query = f"'{folder_id}' in parents and name contains 'dokan_db_backup_' and trashed = false and createdTime < '{cutoff_date}Z'"
        results = service.files().list(
            q=query,
            pageSize=100,
            fields="files(id, name, createdTime)"
        ).execute()

        old_files = results.get("files", [])
        if old_files:
            logger.info(f"Found {len(old_files)} old backup(s) to prune (> {retention_days} days old)...")
            for f in old_files:
                fid = f.get("id")
                fname = f.get("name")
                service.files().delete(fileId=fid).execute()
                logger.info(f"Deleted old backup: {fname} (ID: {fid})")
        else:
            logger.info("No expired backups found in Google Drive to prune.")
    except Exception as e:
        logger.warning(f"Error while cleaning up old backups: {e}")

def send_backup_notification_email(result: dict, file_size_kb: float = 0.0):
    """Send backup success or failure notification email via Brevo API."""
    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    notify_to = os.environ.get("BACKUP_NOTIFY_EMAIL", "").strip()
    sender_email = os.environ.get("BREVO_SENDER_EMAIL", "").strip() or notify_to
    sender_name = os.environ.get("BREVO_SENDER_NAME", "Hasanah Tech Solutions").strip()
    project_label = os.environ.get("BACKUP_PROJECT_LABEL", "Dokan ERP").strip()

    if not api_key or not notify_to or not sender_email:
        logger.info("Brevo email notification skipped (missing BREVO_API_KEY or BACKUP_NOTIFY_EMAIL).")
        return

    import pytz
    import requests

    dhaka_now = datetime.now(pytz.timezone("Asia/Dhaka")).strftime("%Y-%m-%d %I:%M:%S %p (Asia/Dhaka)")
    is_success = result.get("status") == "success"

    if is_success:
        subject = f"[SUCCESS] {project_label} - Google Drive Backup"
        fname = result.get("file_name", "")
        link = result.get("link") or ""
        gdrive_id = result.get("gdrive_id") or ""
        html_content = (
            f"<h2>Google Drive Backup Successful</h2>"
            f"<p><b>Project:</b> {project_label}</p>"
            f"<p><b>Time:</b> {dhaka_now}</p>"
            f"<p><b>File Name:</b> {fname}</p>"
            f"<p><b>Compressed Size:</b> {file_size_kb:.2f} KB</p>"
            f"<p><b>Google Drive File ID:</b> {gdrive_id}</p>"
            + (f"<p><b>Drive Link:</b> <a href='{link}'>{link}</a></p>" if link else "")
        )
    else:
        subject = f"[FAILED] {project_label} - Google Drive Backup Error"
        err_msg = result.get("error", "Unknown error")
        html_content = (
            f"<h2 style='color:#dc2626;'>Google Drive Backup Failed</h2>"
            f"<p><b>Project:</b> {project_label}</p>"
            f"<p><b>Time:</b> {dhaka_now}</p>"
            f"<p><b>Error Details:</b></p>"
            f"<pre style='background:#f8fafc;padding:12px;border:1px solid #e2e8f0;'>{err_msg}</pre>"
        )

    try:
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": api_key,
                "content-type": "application/json",
                "accept": "application/json",
            },
            json={
                "sender": {"name": sender_name, "email": sender_email},
                "to": [{"email": notify_to}],
                "subject": subject,
                "htmlContent": html_content,
            },
            timeout=15,
        )
        if 200 <= resp.status_code < 300:
            logger.info(f"Backup notification email sent to {notify_to} ({subject}).")
        else:
            logger.warning(f"Brevo email notification returned {resp.status_code}: {resp.text}")
    except Exception as mail_err:
        logger.warning(f"Failed to send backup notification email: {mail_err}")


def perform_full_backup_to_gdrive():
    """Coordinates taking the backup, uploading to Google Drive, and removing local temp file"""
    logger.info("=== STARTING DOKAN AUTOMATED BACKUP PROCEDURE ===")
    backup_path = None
    try:
        backup_path, backup_filename = generate_database_backup()
        file_size_kb = os.path.getsize(backup_path) / 1024.0 if backup_path and os.path.exists(backup_path) else 0.0
        file_info = upload_to_gdrive(backup_path, filename=backup_filename)
        
        # Cleanup old backups from Google Drive (keep last 30 days by default)
        retention_days = int(os.environ.get("BACKUP_RETENTION_DAYS", "30"))
        prune_old_gdrive_backups(retention_days=retention_days)

        logger.info(f"=== BACKUP FINISHED SUCCESSFULLY: {backup_filename} ===")
        res = {
            "status": "success",
            "file_name": backup_filename,
            "gdrive_id": file_info.get("id"),
            "link": file_info.get("webViewLink")
        }
        send_backup_notification_email(res, file_size_kb=file_size_kb)
        return res
    except Exception as e:
        logger.error(f"Backup failed with error: {e}", exc_info=True)
        res = {
            "status": "error",
            "error": str(e)
        }
        send_backup_notification_email(res)
        return res
    finally:
        # Remove temporary file on local disk to save container space
        if backup_path and os.path.exists(backup_path):
            try:
                os.remove(backup_path)
                logger.info("Cleaned up local temporary backup file.")
            except Exception:
                pass
