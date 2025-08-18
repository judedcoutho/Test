import time
import os
import traceback
import sys
import stat
import signal
import redis
import json
import mysql.connector
import paramiko
import pandas as pd
import re
import random
import subprocess
from datetime import datetime
from openpyxl import load_workbook, Workbook
from openpyxl.styles import Font

# Configuration
LOG_BASE_DIR = "Logs"
DB_HOST = "10.1.1.113"
DB_PORT = 3306
DB_USER = "parcxserver"
DB_PASSWORD = "StTa36mHGPg2KfWY"
DB_NAME = "parking_guidance_system"
REDIS_HOST = "10.1.1.113"
REDIS_PORT = 6379
EXCEL_PATH = "organized_test_images.xlsx"
IMAGE_FOLDER = "test_images/matched"
ANALYSIS_SCRIPT = "analyze_PGS_results.py"

# Performance parameters
INITIAL_MAX_CAMERAS = None    # Start with all matching cameras (no initial limit)
CAMERA_REDUCTION_STEP = 40    # Reduce by 20 cameras each iteration
MIN_CAMERAS = 20              # Never go below this number
SUCCESS_TARGET = 90.0         # Target success percentage
WAIT_AFTER_PROCESSING = 15*60 # 15 minutes wait for processing
WAIT_BETWEEN_RUNS = 1*60      # 1 minutes between runs

# Global variables
system_settings = {}
system_hosts = {}
active_cameras = {}
current_max_cameras = INITIAL_MAX_CAMERAS  # Tracks dynamic maximum

def write_log(function_name, message):
    os.makedirs(LOG_BASE_DIR, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    log_file = os.path.join(LOG_BASE_DIR, f"find_server_max_camera_processing_log_{datetime.now().strftime('%Y-%m-%d')}.log")
    log_entry = f"[{timestamp}] [FUNCTION: {function_name}] {message}\n"
    with open(log_file, "a") as f:
        f.write(log_entry)
    print(message)

def write_exception(function_name, exception):
    os.makedirs(LOG_BASE_DIR, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    exc_file = os.path.join(LOG_BASE_DIR, f"find_server_max_camera_processing_exception_log_{datetime.now().strftime('%Y-%m-%d')}.log")
    exc_type, exc_value, exc_traceback = sys.exc_info()
    stack_trace = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    log_entry = (
        f"[{timestamp}] [EXCEPTION IN: {function_name}]\n"
        f"Exception Type: {type(exception).__name__}\n"
        f"Exception Message: {str(exception)}\n"
        f"Stack Trace:\n{stack_trace}\n"
        f"{'-'*80}\n"
    )
    with open(exc_file, "a") as f:
        f.write(log_entry)
    print(f"Exception in {function_name}: {str(exception)}")

def load_configuration_from_db():
    global system_settings, system_hosts
    function_name = "load_configuration_from_db"
    try:
        conn = mysql.connector.connect(
            user=DB_USER,
            password=DB_PASSWORD,
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME
        )
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM system_settings where setting_status = 1")
        system_settings_temp = cursor.fetchall()
        system_settings = {
            item['setting_name']: item['setting_value']
            for item in system_settings_temp
        }

        cursor.execute("SELECT * FROM system_hosts where status = 1")
        system_hosts_temp = cursor.fetchall()
        cursor.close()
       
        system_hosts = {
            item['host_ip']: {
                'host_name': item['host_name'],
                'username': item['user_name'],
                'password': item['password']
            }
            for item in system_hosts_temp
        }
        
        write_log(function_name, "Configuration loaded successfully")
        conn.close()
    except Exception as e:
        write_exception(function_name, e)

def fetch_cameras_for_processing_from_redis():
    global active_cameras
    function_name = "fetch_cameras_for_processing_from_redis"
    try:
        r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
        cursor = 0
        active_cameras = {}

        while True:
            cursor, keys = r.scan(cursor=cursor, match="system_camera:*", count=100)
            for key in keys:
                if r.type(key) == 'hash':
                    status = r.hget(key, "status")
                    if status == "1":
                        camera_data = r.hgetall(key)
                        active_cameras[key] = camera_data
            if cursor == 0:
                break

        write_log(function_name, f"Loaded {len(active_cameras)} active cameras")
    except Exception as e:
        write_exception(function_name, e)

def extract_yml_file_from_image_name(image_filename):
    match = re.search(r'yml_\d+', image_filename)
    return match.group() + ".yml" if match else None

def get_matching_cameras_for_image(image_filename):
    function_name = "get_matching_cameras_for_image"
    try:
        yml_key = extract_yml_file_from_image_name(image_filename)
        if not yml_key:
            write_log(function_name, f"No YML pattern in filename: {image_filename}")
            return []

        matching_cameras = []
        for camera_key, data in active_cameras.items():
            coord_a = data.get("coordinates_file_A", "").strip()
            coord_b = data.get("coordinates_file_B", "").strip()
            if coord_a == yml_key or coord_b == yml_key:
                matching_cameras.append((camera_key, data))

        # Apply current maximum if set
        if current_max_cameras is not None and len(matching_cameras) > current_max_cameras:
            selected = random.sample(matching_cameras, current_max_cameras)
            write_log(function_name, 
                    f"Selecting {current_max_cameras}/{len(matching_cameras)} cameras (current limit)")
            return selected
        
        return matching_cameras

    except Exception as e:
        write_exception(function_name, e)
        return []

def upload_image_for_camera(image_filename, cam_key):
    global system_settings, system_hosts
    function_name = "upload_image_for_camera"
    try:
        image_host_ip = system_settings.get("camera_images_host_ip")
        upload_folder = system_settings.get("camera_images_path")
        host_creds = system_hosts.get(image_host_ip, {})
        
        if not all([image_host_ip, upload_folder, host_creds]):
            write_log(function_name, "Missing configuration for image upload")
            return None

        cam_data = active_cameras.get(cam_key)
        if not cam_data:
            write_log(function_name, f"Invalid camera key: {cam_key}")
            return None

        cam_number = cam_key.split(":")[-1]
        local_image_path = os.path.join(IMAGE_FOLDER, image_filename)
        
        if not os.path.isfile(local_image_path):
            write_log(function_name, f"Image not found: {local_image_path}")
            return None

        # SSH Upload
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(
            hostname=image_host_ip,
            username=host_creds["username"],
            password=host_creds["password"]
        )
        sftp = ssh.open_sftp()

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        remote_image_path = f"{upload_folder}/{cam_number}_{timestamp}_{image_filename}"
        sftp.put(local_image_path, remote_image_path)
        sftp.close()
        ssh.close()

        # Construct URL
        web_path = remote_image_path.replace("opt/parcx/html", "")
        url = f"http://{image_host_ip}/{web_path}"
        write_log(function_name, f"Image uploaded to: {url}")
        return url

    except Exception as e:
        write_exception(function_name, e)
        return None

def update_image_record_by_yml(cam_key, image_url, yml_file_name):
    function_name = "update_image_record_by_yml"
    try:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=0, decode_responses=True)
        camera_data = r.hgetall(cam_key)

        coord_A = camera_data.get("coordinates_file_A", "").strip()
        coord_B = camera_data.get("coordinates_file_B", "").strip()

        if yml_file_name == coord_A:
            image_field, datetime_field = "image_url_A", "captured_date_time_A"
        elif yml_file_name == coord_B:
            image_field, datetime_field = "image_url_B", "captured_date_time_B"
        else:
            write_log(function_name, f"YML not matched for {cam_key}")
            return

        r.hset(cam_key, mapping={
            image_field: image_url,
            datetime_field: now
        })

        camera_number = cam_key.split(":")[-1]
        conn = mysql.connector.connect(
            user=DB_USER,
            password=DB_PASSWORD,
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME
        )
        cursor = conn.cursor()

        sql = f"""UPDATE system_cameras 
                  SET {image_field} = %s, {datetime_field} = %s 
                  WHERE camera_number = %s"""
        cursor.execute(sql, (image_url, now, camera_number))
        conn.commit()
        cursor.close()
        conn.close()

        write_log(function_name, f"Updated camera {camera_number}")
    except Exception as e:
        write_exception(function_name, e)

def get_output_file_path():
    output_dir = os.path.join(os.path.dirname(EXCEL_PATH), "PGS_test_results")
    os.makedirs(output_dir, exist_ok=True)
    os.chmod(output_dir, stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return os.path.join(output_dir, f"pgs_test_results_{timestamp}.xlsx")

def update_cameras_and_restart_daemon(camera_list):
    """
    1. Updates camera status in DB
    2. Finds and restarts the newest PGS daemon by version date
    """
    function_name = "update_cameras_and_restart_daemon"
    
    if not camera_list:
        write_log(function_name, "No cameras provided for update")
        return False

    try:
        # 1. Update all cameras in database
        with mysql.connector.connect(
            user=DB_USER,
            password=DB_PASSWORD,
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME
        ) as conn:
            with conn.cursor() as cursor:
                camera_numbers = [camera_key.split(":")[-1] for camera_key, _ in camera_list]
                update_query = """
                    UPDATE system_cameras 
                    SET assigned_occupancy_detection_daemon = 0
                    WHERE camera_number IN ({})
                """.format(','.join(['%s']*len(camera_numbers)))
                
                cursor.execute(update_query, camera_numbers)
                conn.commit()
                write_log(function_name, f"Updated {len(camera_numbers)} cameras in DB")

        # 2. Get the host from system_hosts
        if not system_hosts:
            write_log(function_name, "No hosts configured in system_hosts")
            return False

        host_ip, host_info = next(iter(system_hosts.items()))

        # 3. Find and restart newest daemon by version date
        daemon_dir = "/opt/parcx/Daemons"
        
        # Command to list and sort by version date (YYYYMMDD) in descending order
        find_newest_cmd = f"""
            ls {daemon_dir}/PGS_OccupancyDetection_* | 
            awk -F'_' '{{print $NF}}' | 
            sort -rn | 
            head -1 | 
            xargs -I{{}} find {daemon_dir} -name "*_{{}}"
        """
        
        with paramiko.SSHClient() as ssh:
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(
                hostname=host_ip,
                username=host_info["username"],
                password=host_info["password"],
                timeout=15
            )

            # Find newest daemon version
            stdin, stdout, stderr = ssh.exec_command(find_newest_cmd)
            daemon_path = stdout.read().decode().strip()
            
            if not daemon_path:
                write_log(function_name, "No PGS occupancy detection daemon found")
                return False

            write_log(function_name, f"Found newest daemon: {daemon_path}")

            # Kill any existing daemon processes
            ssh.exec_command("pkill -f 'PGS_OccupancyDetection_' || true")
            time.sleep(3)  # Wait for process termination
            write_log(function_name, "Killed any existing PGS daemon processes")

            # Start new daemon instance
            start_cmd = f"nohup {daemon_path} >/dev/null 2>&1 &"
            stdin, stdout, stderr = ssh.exec_command(start_cmd)
            exit_status = stdout.channel.recv_exit_status()

            if exit_status == 0:
                write_log(function_name, f"Successfully restarted newest PGS daemon: {os.path.basename(daemon_path)}")
                return True
            
            error = stderr.read().decode().strip()
            write_log(function_name, f"Failed to restart daemon. Error: {error}")
            return False

    except Exception as e:
        write_exception(function_name, e)
        return False
def process_images_to_new_excel(original_excel_path, new_excel_path):
    """Process images and create new Excel with camera assignments"""
    function_name = "process_images_to_new_excel"
    processed_count = 0
    
    # Initialize all metric fields with proper defaults
    processing_metrics = {
        'upload_start_time': datetime.now(),
        'upload_end_time': None,
        'processing_start_time': None,
        'processing_end_time': None,
        'total_cameras': 0,
        'processed_count': 0,
        'upload_time_seconds': 0,
        'processing_time_seconds': 0,
        'total_time_seconds': 0
    }
    
    try:
        wb_original = load_workbook(original_excel_path)
        ws_original = wb_original.active
        
        wb_output = Workbook()
        ws_output = wb_output.active
        
        # Copy headers
        header = [cell.value for cell in ws_original[1]]
        for col_num, header_value in enumerate(header, 1):
            ws_output.cell(row=1, column=col_num, value=header_value)
        
        # Add camera_id column if needed
        if "camera_number" not in header:
            ws_output.cell(row=1, column=len(header)+1, value="camera_number")
            header.append("camera_number")
        
        output_row_num = 2
        
        # Get all matching cameras first to count total
        all_matching_cameras = []
        for row in ws_original.iter_rows(min_row=2):
            image_filename = str(row[0].value).strip() if row[0].value else ""
            if not image_filename or "unmatched" in image_filename.lower():
                continue
            
            matching = get_matching_cameras_for_image(image_filename)
            if matching:
                all_matching_cameras.extend(matching)
        
        processing_metrics['total_cameras'] = len(all_matching_cameras)
        
        # Process each image
        for row in ws_original.iter_rows(min_row=2):
            image_filename = str(row[0].value).strip() if row[0].value else ""
            if not image_filename or "unmatched" in image_filename.lower():
                continue
            
            matching_cameras = get_matching_cameras_for_image(image_filename)
            if not matching_cameras:
                write_log(function_name, f"No matches for {image_filename}")
                continue

            if matching_cameras:
                daemon_update_start = datetime.now()
                if update_cameras_and_restart_daemon(matching_cameras):
                    write_log(function_name, f"Daemon updated in {(datetime.now() - daemon_update_start).total_seconds():.2f}s")
            
            for cam_key, cam_data in matching_cameras:
                try:
                    upload_start = datetime.now()
                    uploaded_url = upload_image_for_camera(image_filename, cam_key)
                    upload_time = (datetime.now() - upload_start).total_seconds()
                    
                    if not uploaded_url:
                        continue
                    
                    # Copy original data
                    for col_num, cell in enumerate(row, 1):
                        ws_output.cell(row=output_row_num, column=col_num, value=cell.value)
                    
                    # Update URL and camera_id
                    url_col_idx = header.index("server_url") + 1
                    ws_output.cell(row=output_row_num, column=url_col_idx, 
                                 value=f'=HYPERLINK("{uploaded_url}", "{uploaded_url}")').font = Font(color="0000FF", underline="single")
                    
                    cam_col_idx = header.index("camera_number") + 1 if "camera_number" in header else len(header) + 1
                    ws_output.cell(row=output_row_num, column=cam_col_idx, value=cam_key.split(":")[-1])
                    

                    # Update image_upload_datetime with current timestamp
                    if "image_upload_datetime" in header:
                        dt_col_idx = header.index("image_upload_datetime") + 1
                        ws_output.cell(row=output_row_num, column=dt_col_idx, value=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    else:
                        # Append as a new column if it doesn't exist
                        dt_col_idx = len(header) + 1
                        ws_output.cell(row=1, column=dt_col_idx, value="image_upload_datetime")  # header row
                        ws_output.cell(row=output_row_num, column=dt_col_idx, value=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

                    # Update databases
                    yml_file = extract_yml_file_from_image_name(image_filename)
                    update_start = datetime.now()
                    update_image_record_by_yml(cam_key, uploaded_url, yml_file)
                    update_time = (datetime.now() - update_start).total_seconds()
                    
                    processed_count += 1
                    output_row_num += 1
                    write_log(function_name, 
                            f"Processed {image_filename} for camera {cam_key.split(':')[-1]} "
                            f"(Upload: {upload_time:.2f}s, DB Update: {update_time:.2f}s)")
                    
                except Exception as e:
                    write_exception(function_name, e)
                    continue

        processing_metrics['upload_end_time'] = datetime.now()
        processing_metrics['upload_time_seconds'] = (processing_metrics['upload_end_time'] - processing_metrics['upload_start_time']).total_seconds()
        processing_metrics['processed_count'] = processed_count
        
        wb_output.save(new_excel_path)
        wb_original.close()
        wb_output.close()
        
        return {
            'output_path': new_excel_path,
            'metrics': processing_metrics
        }
        
    except Exception as e:
        write_exception(function_name, e)
        return None
    finally:
        if 'wb_original' in locals():
            wb_original.close()
        if 'wb_output' in locals():
            wb_output.close()

def fetch_and_update_all_from_excel(processing_metrics):
    """Fetch space reports from DB and Redis, update Excel with results"""
    function_name = "fetch_and_update_all_from_excel"
    
    # Ensure required fields exist
    processing_metrics.setdefault('processing_start_time', datetime.now())
    processing_metrics.setdefault('processing_end_time', None)
    processing_metrics.setdefault('processed_count', 0)
    processing_metrics.setdefault('skipped_count', 0)
    
    processing_metrics['processing_start_time'] = datetime.now()
    
    try:
        output_dir = os.path.join(os.path.dirname(EXCEL_PATH), "PGS_test_results")
        output_files = sorted(
            [f for f in os.listdir(output_dir) if f.startswith("pgs_test_results_") and f.endswith(".xlsx")],
            key=lambda x: os.path.getmtime(os.path.join(output_dir, x)),
            reverse=True
        )
        
        if not output_files:
            raise FileNotFoundError("No processed output files found")
            
        latest_output = os.path.join(output_dir, output_files[0])
        write_log(function_name, f"Processing output file: {latest_output}")

        wb = load_workbook(latest_output)
        ws = wb.active

        header = [cell.value.strip() if cell.value else "" for cell in ws[1]]
        name_col_idx = header.index("Name")
        url_col_idx = header.index("server_url")
        cam_col_idx = header.index("camera_number")

        # Add new Redis columns if they do not exist
        if "redis_occupancy_detection_datetime" not in header:
            redis_dt_col_idx = len(header)
            ws.cell(row=1, column=redis_dt_col_idx+1, value="redis_occupancy_detection_datetime")
            header.append("redis_occupancy_detection_datetime")
        else:
            redis_dt_col_idx = header.index("redis_occupancy_detection_datetime")
        
        if "redis_occupancy_processed" not in header:
            redis_proc_col_idx = len(header)
            ws.cell(row=1, column=redis_proc_col_idx+1, value="redis_occupancy_processed")
            header.append("redis_occupancy_processed")
        else:
            redis_proc_col_idx = header.index("redis_occupancy_processed")

        # Add new delay column if it doesn't exist
        if "occupancy_detection_delay_seconds" not in header:
            delay_col_idx = len(header)
            ws.cell(row=1, column=delay_col_idx+1, value="occupancy_detection_delay_seconds")
            header.append("occupancy_detection_delay_seconds")
        else:
            delay_col_idx = header.index("occupancy_detection_delay_seconds")

        r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=0, decode_responses=True)

        processed_count = 0
        skipped_count = 0

        for row in ws.iter_rows(min_row=2):
            image_name = str(row[name_col_idx].value).strip() if row[name_col_idx].value else ""
            raw_value = str(row[url_col_idx].value).strip() if row[url_col_idx].value else ""
            cam_number = str(row[cam_col_idx].value).strip() if row[cam_col_idx].value else None

            match = re.search(r'HYPERLINK\("([^"]+)"', raw_value)
            image_url = match.group(1) if match else raw_value

            if not image_name or not image_url or not cam_number:
                skipped_count += 1
                continue

            try:
                time.sleep(0.02)  # Rate limiting
                report_start = datetime.now()

                # --- Fetch space report from DB (existing logic) ---
                with mysql.connector.connect(
                    user=DB_USER,
                    password=DB_PASSWORD,
                    host=DB_HOST,
                    port=DB_PORT,
                    database=DB_NAME
                ) as conn:
                    with conn.cursor() as cursor:
                        sql = """
                            SELECT space_report FROM system_parking_space_report
                            WHERE image_url = %s
                            ORDER BY id DESC LIMIT 1
                        """
                        cursor.execute(sql, (image_url,))
                        db_row = cursor.fetchone()

                if db_row:
                    space_report_json = db_row[0]
                    space_report = json.loads(space_report_json)
                    
                    space_report_col_idx = header.index("space_report") if "space_report" in header else None
                    last_update_col_idx = header.index("last_update_datetime") if "last_update_datetime" in header else None

                    if space_report_col_idx is not None:
                        row[space_report_col_idx].value = space_report_json
                    if last_update_col_idx is not None:
                        row[last_update_col_idx].value = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                    # Fill first two slots (existing logic)
                    first_two_keys = sorted(space_report.keys(), key=int)[:2]
                    for slot_key in first_two_keys:
                        data = space_report[slot_key]
                        slot_num = int(slot_key) + 1
                        prefix = f"S{slot_num}"
                        for i, col_name in enumerate(header):
                            if col_name and col_name.startswith(prefix) and "System" in col_name and "ANPR" not in col_name:
                                if "Occupancy" in col_name:
                                    row[i].value = data.get("status", "")
                                elif "Object" in col_name:
                                    row[i].value = data.get("object", "")

                # --- Fetch Redis occupancy detection ---
                redis_key = f"system_camera:{cam_number}"
                cam_data = r.hgetall(redis_key)
                occupancy_dt = None
                captured_dt = None
                processed_flag = "NO"

                if cam_data:
                    if cam_data.get("image_url_A") == image_url:
                        occupancy_dt = cam_data.get("occupancy_detection_date_time_A")
                        captured_dt = cam_data.get("captured_date_time_A")
                    elif cam_data.get("image_url_B") == image_url:
                        occupancy_dt = cam_data.get("occupancy_detection_date_time_B")
                        captured_dt = cam_data.get("captured_date_time_B")

                row[redis_dt_col_idx].value = occupancy_dt
                if occupancy_dt and captured_dt:
                    try:
                        dt_occupancy = datetime.strptime(occupancy_dt, "%Y-%m-%d %H:%M:%S")
                        dt_captured = datetime.strptime(captured_dt, "%Y-%m-%d %H:%M:%S")
                        processed_flag = "YES" if dt_occupancy > dt_captured else "NO"
                    except:
                        processed_flag = "NO"
                row[redis_proc_col_idx].value = processed_flag

                # During row processing, after redis occupancy update
                row[delay_col_idx].value = 0  # default

                if processed_flag == "YES":
                    try:
                        # Get image upload datetime from Excel
                        img_upload_dt_str = row[header.index("image_upload_datetime")].value
                        if img_upload_dt_str:
                            dt_upload = datetime.strptime(str(img_upload_dt_str), "%Y-%m-%d %H:%M:%S")
                            dt_occupancy = datetime.strptime(occupancy_dt, "%Y-%m-%d %H:%M:%S")
                            delay_seconds = (dt_occupancy - dt_upload).total_seconds()
                            row[delay_col_idx].value = int(delay_seconds)
                    except Exception as e:
                        row[delay_col_idx].value = 0

                processed_count += 1
                write_log(function_name, f"[✓] Updated {image_name} | Redis: {occupancy_dt} | Processed: {processed_flag}")

            except Exception as e:
                write_exception(function_name, f"Error processing {image_name}: {e}")
                skipped_count += 1
                continue

        processing_metrics['processing_end_time'] = datetime.now()
        processing_metrics['processed_count'] = processed_count
        processing_metrics['skipped_count'] = skipped_count
        processing_metrics['processing_time_seconds'] = (
            processing_metrics['processing_end_time'] - processing_metrics['processing_start_time']
        ).total_seconds()
        processing_metrics['total_time_seconds'] = (
            processing_metrics.get('upload_time_seconds', 0) + processing_metrics['processing_time_seconds']
        )

        temp_path = latest_output + ".tmp"
        wb.save(temp_path)
        os.replace(temp_path, latest_output)
        os.chmod(latest_output, stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO)
        wb.close()

        write_log(function_name, f"[✅] Completed. Processed: {processed_count}, Skipped: {skipped_count}")
        return {
            'processed_file': latest_output,
            'metrics': processing_metrics
        }

    except Exception as e:
        write_exception(function_name, e)
        return None
    finally:
        if 'wb' in locals():
            wb.close()

def run_analysis_script(processing_metrics):
    """Execute analysis script, update metrics, and return comprehensive results"""
    function_name = "run_analysis_script"
    
    try:
        # Run the analysis script to get success rate data
        result = subprocess.run(
            ["python3.13", ANALYSIS_SCRIPT],
            check=True,
            capture_output=True,
            text=True
        )
        
        # Parse the analysis results file
        analysis_file = "PGS_test_results_analysis.xlsx"
        if not os.path.exists(analysis_file):
            write_log(function_name, f"Analysis file not found: {analysis_file}")
            return None

        df = pd.read_excel(analysis_file)
        if df.empty:
            write_log(function_name, "Analysis file is empty")
            return None

        # Get the most recent result
        latest_result = df.iloc[-1].to_dict()
        success_rate = latest_result.get('percent_with_data', 0)
        total_rows = latest_result.get('total_rows', 0)
        rows_with_data = latest_result.get('rows_with_data', 0)

        # Update workbook with timing metrics
        wb = load_workbook(analysis_file)
        ws = wb.active
        headers = [cell.value for cell in ws[1]]

        # Prepare all metrics with defaults
        metrics = {
            'upload_start_time': processing_metrics.get('upload_start_time', datetime.now()),
            'upload_end_time': processing_metrics.get('upload_end_time', datetime.now()),
            'processing_start_time': processing_metrics.get('processing_start_time', datetime.now()),
            'processing_end_time': processing_metrics.get('processing_end_time', datetime.now()),
            'total_cameras': processing_metrics.get('total_cameras', 0),
            'processed_count': processing_metrics.get('processed_count', 0),
            'upload_time_seconds': processing_metrics.get('upload_time_seconds', 0),
            'processing_time_seconds': processing_metrics.get('processing_time_seconds', 0),
            'total_time_seconds': processing_metrics.get('total_time_seconds', 0),
            'success_rate': success_rate,
            'total_rows': total_rows,
            'rows_with_data': rows_with_data
        }

        # Columns to add/update
        new_columns = {
            'total_cameras': metrics['total_cameras'],
            'processed_cameras': metrics['processed_count'],
            'upload_time_seconds': round(metrics['upload_time_seconds'], 2),
            'processing_time_seconds': round(metrics['processing_time_seconds'], 2),
            'total_time_seconds': round(metrics['total_time_seconds'], 2),
            'upload_start_time': metrics['upload_start_time'].strftime('%Y-%m-%d %H:%M:%S'),
            'upload_end_time': metrics['upload_end_time'].strftime('%Y-%m-%d %H:%M:%S'),
            'processing_start_time': metrics['processing_start_time'].strftime('%Y-%m-%d %H:%M:%S'),
            'processing_end_time': metrics['processing_end_time'].strftime('%Y-%m-%d %H:%M:%S')
        }

        # Add missing columns
        col_index = len(headers) + 1
        for col_name, value in new_columns.items():
            if col_name not in headers:
                ws.cell(row=1, column=col_index, value=col_name)
                headers.append(col_name)
                col_index += 1

        # Update values in last row
        last_row = ws.max_row
        for col_name, value in new_columns.items():
            col_idx = headers.index(col_name) + 1 if col_name in headers else None
            if col_idx:
                ws.cell(row=last_row, column=col_idx, value=value)

        # Save changes
        temp_file = analysis_file + ".tmp"
        wb.save(temp_file)
        os.replace(temp_file, analysis_file)

        write_log(function_name, "Analysis completed successfully")
        
        # Return all required parameters
        return {
            'analysis_file': analysis_file,
            'success_rate': success_rate,
            'total_rows': total_rows,
            'rows_with_data': rows_with_data,
            'total_cameras': metrics['total_cameras'],
            'processed_cameras': metrics['processed_count'],
            'upload_time_seconds': metrics['upload_time_seconds'],
            'processing_time_seconds': metrics['processing_time_seconds'],
            'total_time_seconds': metrics['total_time_seconds'],
            'metrics': metrics  # Contains all metrics for future updates
        }

    except subprocess.CalledProcessError as e:
        write_exception(function_name, f"Analysis script failed: {e.stderr}")
        return None
    except Exception as e:
        write_exception(function_name, e)
        return None
    finally:
        if 'wb' in locals():
            wb.close()

def analyze_results_file(results_file):
    try:
        df = pd.read_excel(results_file)
        total_rows = len(df)
        if total_rows == 0:
            return 0.0
        
        rows_with_data = df['space_report'].notna().sum()
        return (rows_with_data / total_rows) * 100
        
    except Exception as e:
        write_exception("analyze_results_file", e)
        return 0.0

def get_max_matching_cameras_count():
    """Scan through images to find maximum matching cameras count"""
    max_count = 0
    try:
        wb = load_workbook(EXCEL_PATH)
        ws = wb.active
        
        for row in ws.iter_rows(min_row=2):
            image_filename = str(row[0].value).strip() if row[0].value else ""
            if not image_filename or "unmatched" in image_filename.lower():
                continue
            
            yml_key = extract_yml_file_from_image_name(image_filename)
            if not yml_key:
                continue
                
            count = 0
            for camera_key, data in active_cameras.items():
                coord_a = data.get("coordinates_file_A", "").strip()
                coord_b = data.get("coordinates_file_B", "").strip()
                if coord_a == yml_key or coord_b == yml_key:
                    count += 1
            
            if count > max_count:
                max_count = count
                
        wb.close()
        write_log("get_max_matching_cameras_count", 
                f"Maximum matching cameras found: {max_count}")
        return max_count
        
    except Exception as e:
        write_exception("get_max_matching_cameras_count", e)
        return 250  # Fallback value

def adjust_camera_limit(current_success_rate):
    global current_max_cameras
    
    if current_success_rate < SUCCESS_TARGET:
        if current_max_cameras is None:
            # First reduction - set to (max found - reduction step)
            max_found = get_max_matching_cameras_count()
            new_limit = max(MIN_CAMERAS, max_found - CAMERA_REDUCTION_STEP)
        else:
            # Subsequent reductions
            new_limit = max(MIN_CAMERAS, current_max_cameras - CAMERA_REDUCTION_STEP)
        
        if new_limit != current_max_cameras:
            write_log("adjust_camera_limit",
                    f"Reducing camera limit from {current_max_cameras} to {new_limit} "
                    f"(Success rate: {current_success_rate:.1f}% < {SUCCESS_TARGET}%)")
            current_max_cameras = new_limit
        else:
            write_log("adjust_camera_limit",
                    f"Already at minimum camera limit: {current_max_cameras}")
    else:
        write_log("adjust_camera_limit",
                 f"Success rate {current_success_rate:.1f}% meets target {SUCCESS_TARGET}%")

def signal_handler(sig, frame):
    write_log("signal_handler", "Shutting down gracefully...")
    sys.exit(0)

def reset_and_restart_supervisor_and_occupancy():
    """
    1. Kill any existing daemons first (PGS_SuperVisorDaemon_*, PGS_OccupancyDetection_*)
    2. Reset DB: set image_url_A, image_url_B to '' and assigned_occupancy_detection_daemon to 0
    3. Flush Redis completely (no password)
    4. Start the latest PGS_SuperVisorDaemon
    5. Wait 1 second
    6. Start the latest PGS_OccupancyDetection daemon
    """
    function_name = "reset_and_restart_supervisor_and_occupancy"

    try:
        if not system_hosts:
            write_log(function_name, "No hosts configured in system_hosts")
            return False

        host_ip, host_info = next(iter(system_hosts.items()))
        daemon_dir = "/opt/parcx/Daemons"

        # 1. Kill existing daemons FIRST
        with paramiko.SSHClient() as ssh:
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(
                hostname=host_ip,
                username=host_info["username"],
                password=host_info["password"],
                timeout=15
            )

            ssh.exec_command("pkill -f 'PGS_SuperVisorDaemon_' || true")
            ssh.exec_command("pkill -f 'PGS_OccupancyDetection_' || true")
            write_log(function_name, "Killed any existing daemons")
            time.sleep(2)  # Give them time to shut down

        # 2. Reset DB camera fields
        with mysql.connector.connect(
            user=DB_USER,
            password=DB_PASSWORD,
            host=DB_HOST,
            port=DB_PORT,
            database=DB_NAME
        ) as conn:
            with conn.cursor() as cursor:
                update_query = """
                    UPDATE system_cameras
                    SET image_url_A = '',
                        image_url_B = '',
                        assigned_occupancy_detection_daemon = 0
                """
                cursor.execute(update_query)
                conn.commit()
                write_log(function_name, "Reset image_url_A, image_url_B and assigned_occupancy_detection_daemon for all cameras")

        # 3. Flush Redis (no password)
        r = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=0)
        r.flushall()
        write_log(function_name, "Flushed all Redis databases")

        # 4. Restart daemons
        with paramiko.SSHClient() as ssh:
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(
                hostname=host_ip,
                username=host_info["username"],
                password=host_info["password"],
                timeout=15
            )

            # Find latest PGS_SuperVisorDaemon
            find_supervisor_cmd = f"""
                ls {daemon_dir}/PGS_SuperVisorDaemon_* 2>/dev/null |
                awk -F'_' '{{print $NF}}' |
                sort -rn |
                head -1 |
                xargs -I{{}} find {daemon_dir} -name "*_{{}}"
            """
            stdin, stdout, stderr = ssh.exec_command(find_supervisor_cmd)
            supervisor_path = stdout.read().decode().strip()

            if not supervisor_path:
                write_log(function_name, "No PGS_SuperVisorDaemon found")
                return False

            ssh.exec_command(f"nohup {supervisor_path} >/dev/null 2>&1 &")
            write_log(function_name, f"Started latest PGS_SuperVisorDaemon: {supervisor_path}")

            time.sleep(1)

            # Find latest PGS_OccupancyDetection daemon
            find_occ_cmd = f"""
                ls {daemon_dir}/PGS_OccupancyDetection_* 2>/dev/null |
                awk -F'_' '{{print $NF}}' |
                sort -rn |
                head -1 |
                xargs -I{{}} find {daemon_dir} -name "*_{{}}"
            """
            stdin, stdout, stderr = ssh.exec_command(find_occ_cmd)
            occ_path = stdout.read().decode().strip()

            if not occ_path:
                write_log(function_name, "No PGS_OccupancyDetection daemon found")
                return False

            ssh.exec_command(f"nohup {occ_path} >/dev/null 2>&1 &")
            write_log(function_name, f"Started latest PGS_OccupancyDetection daemon: {occ_path}")

        return True

    except Exception as e:
        write_exception(function_name, e)
        return False

def process_images_by_yml(original_excel_path, new_excel_path, wait_after_iteration=600):
    """
    Process images grouped by YML logic with metrics tracking.
    For each unique YML:
    - Upload images corresponding to that YML
    - Update Redis & DB
    - Track processing metrics
    - After all YMLs processed, wait before fetching reports
    """
    function_name = "process_images_by_yml"
    processed_count = 0
    
    # Initialize all metric fields
    processing_metrics = {
        'upload_start_time': datetime.now(),
        'upload_end_time': None,
        'processing_start_time': datetime.now(),
        'processing_end_time': None,
        'total_cameras': 0,
        'processed_count': 0,
        'upload_time_seconds': 0,
        'processing_time_seconds': 0,
        'total_time_seconds': 0
    }
    
    try:
        wb_original = load_workbook(original_excel_path)
        ws_original = wb_original.active
        
        wb_output = Workbook()
        ws_output = wb_output.active
        
        # Copy headers
        header = [cell.value for cell in ws_original[1]]
        for col_num, header_value in enumerate(header, 1):
            ws_output.cell(row=1, column=col_num, value=header_value)
        
        # Add camera_number column if needed
        if "camera_number" not in header:
            ws_output.cell(row=1, column=len(header)+1, value="camera_number")
            header.append("camera_number")
        
        output_row_num = 2
        
        # Build YML set and image map
        yml_set = set()
        image_map = {}
        for row in ws_original.iter_rows(min_row=2):
            image_filename = str(row[0].value).strip() if row[0].value else ""
            if not image_filename or "unmatched" in image_filename.lower():
                continue
            yml_file = extract_yml_file_from_image_name(image_filename)
            if not yml_file:
                continue
            yml_set.add(yml_file)
            image_map.setdefault(yml_file, []).append(image_filename)
        
        # Count total matching cameras
        total_matching_cameras = 0
        for images in image_map.values():
            for img in images:
                total_matching_cameras += len(get_matching_cameras_for_image(img))
        processing_metrics['total_cameras'] = total_matching_cameras
        
        # Process each YML
        for yml_file in sorted(yml_set):
            images_for_yml = image_map[yml_file]
            write_log(function_name, f"Processing YML: {yml_file} with {len(images_for_yml)} image(s)")
            
            for image_filename in images_for_yml:
                matching_cameras = get_matching_cameras_for_image(image_filename)
                if not matching_cameras:
                    write_log(function_name, f"No matches for {image_filename}")
                    continue
                
                # Optional: update daemon if required
                if matching_cameras:
                    daemon_update_start = datetime.now()
                    if update_cameras_and_restart_daemon(matching_cameras):
                        write_log(function_name, f"Daemon updated in {(datetime.now() - daemon_update_start).total_seconds():.2f}s")
                
                # Upload & update DB/Redis
                for cam_key, cam_data in matching_cameras:
                    try:
                        upload_start = datetime.now()
                        uploaded_url = upload_image_for_camera(image_filename, cam_key)
                      
                        
                        if not uploaded_url:
                            continue
                        
                        # Copy original row to output
                        row = next(r for r in ws_original.iter_rows(min_row=2) if str(r[0].value).strip() == image_filename)
                        for col_num, cell in enumerate(row, 1):
                            ws_output.cell(row=output_row_num, column=col_num, value=cell.value)
                        
                        # Update URL & camera_number
                        url_col_idx = header.index("server_url") + 1
                        ws_output.cell(row=output_row_num, column=url_col_idx, 
                                     value=f'=HYPERLINK("{uploaded_url}", "{uploaded_url}")').font = Font(color="0000FF", underline="single")
                        
                        cam_col_idx = header.index("camera_number") + 1 if "camera_number" in header else len(header) + 1
                        ws_output.cell(row=output_row_num, column=cam_col_idx, value=cam_key.split(":")[-1])
                        
                        # Update image_upload_datetime
                        dt_col_idx = header.index("image_upload_datetime")+1 if "image_upload_datetime" in header else len(header)+1
                        if "image_upload_datetime" not in header:
                            ws_output.cell(row=1, column=dt_col_idx, value="image_upload_datetime")
                            header.append("image_upload_datetime")
                        ws_output.cell(row=output_row_num, column=dt_col_idx, value=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                        
                        # Update DB/Redis
                        update_start = datetime.now()
                        update_image_record_by_yml(cam_key, uploaded_url, yml_file)
                        update_time = (datetime.now() - update_start).total_seconds()
                        processing_metrics['processing_time_seconds'] += update_time
                        
                        processed_count += 1
                        output_row_num += 1
                        
                        # Update metrics
                        upload_time = (datetime.now() - upload_start).total_seconds()
                        write_log(function_name, f"Processed {image_filename} for camera {cam_key.split(':')[-1]} (Upload: {upload_time:.2f}s, DB: {update_time:.2f}s)")
                        processing_metrics['upload_time_seconds'] += upload_time
                        
                    except Exception as e:
                        write_exception(function_name, e)
                        continue
        
        processing_metrics['upload_end_time'] = datetime.now()
        processing_metrics['processing_end_time'] = datetime.now()
        processing_metrics['processed_count'] = processed_count
        processing_metrics['total_time_seconds'] = (processing_metrics['processing_end_time'] - processing_metrics['processing_start_time']).total_seconds()
        
        wb_output.save(new_excel_path)
        wb_original.close()
        wb_output.close()
        
        write_log(function_name, f"YML iteration completed, waiting {wait_after_iteration//60} minutes before fetching reports")
        time.sleep(wait_after_iteration)
        
        return {
            'output_path': new_excel_path,
            'metrics': processing_metrics
        }
        
    except Exception as e:
        write_exception(function_name, e)
        return None
    finally:
        if 'wb_original' in locals():
            wb_original.close()
        if 'wb_output' in locals():
            wb_output.close()



def main():
    signal.signal(signal.SIGINT, signal_handler)
    write_log("main", "Program started")

    write_log("main", "Loading configuration from the database...")
    # Load configuration
    load_configuration_from_db()
    fetch_cameras_for_processing_from_redis()

    write_log("main", "Resetting and restarting daemons...")
    if not reset_and_restart_supervisor_and_occupancy():
        write_log("main", "Failed to reset and restart daemons")
        return
    
    try:
        while True:
         
            
            # Process images and get timing metrics
            output_path = get_output_file_path()
            process_result = process_images_by_yml(EXCEL_PATH, output_path, wait_after_iteration=0*60)
            
            
            if not process_result:
                write_log("main", "Image processing failed")
                continue
                
            processing_metrics = process_result['metrics']

                    # SystemExit(0)
            
            # Wait for processing
            write_log("main", f"Waiting {WAIT_AFTER_PROCESSING//60} minutes for processing... Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            time.sleep(WAIT_AFTER_PROCESSING)
            
            # Fetch space reports with timing
            fetch_result = fetch_and_update_all_from_excel(processing_metrics)
            
            if not fetch_result:
                write_log("main", "Space report processing failed")
                continue
                
            processing_metrics.update(fetch_result['metrics'])
            
            # Run analysis with enhanced metrics
            analysis_results = run_analysis_script(processing_metrics)
            
            if analysis_results:
                success_rate = analysis_results['success_rate']
                write_log("main", 
                        f"Analysis results - Success: {success_rate:.2f}% | "
                        f"Cameras: {analysis_results['processed_cameras']}/{analysis_results['total_cameras']} | "
                        f"Total Time: {analysis_results['total_time_seconds']:.2f}s")
                
                adjust_camera_limit(success_rate)
                
                if success_rate >= SUCCESS_TARGET:
                    write_log("main", f"Target success rate of {SUCCESS_TARGET}% achieved!")
                    break
            else:
                write_log("main", "Failed to get analysis results")
            
            # Wait before next run
            write_log("main", f"Waiting {WAIT_BETWEEN_RUNS//60} minutes before next run... Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            time.sleep(WAIT_BETWEEN_RUNS)
            
    except Exception as e:
        write_exception("main", e)
        sys.exit(1)

if __name__ == "__main__":
    main()