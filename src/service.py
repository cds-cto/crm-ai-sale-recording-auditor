# ******* External Imports
import requests
import configparser
import os
import time
from datetime import datetime, timedelta, timezone
import re
import json
import pytz
import base64
import csv

# ******* Project Imports
from constant import TRANSACTION_CODES
from gpt_service import GPTService
from crm_api_service import CrmAPIService
from mongoDB import MongoConnect
from models import RecordingBatchModel, RecordingModel
from reporting_service import ReportingService
from transcribe_service import TranscribeService
from validation_service import ValidationService
from sqlconnect import SqlConnect
from auditor_service import AuditorService, AuditPermanentError


class AISaleService:
    def __init__(self):
        self.current_folder = os.path.dirname(os.path.abspath(__file__))
        config_file_path = os.path.join(self.current_folder, "config.ini")
        config = configparser.ConfigParser()
        config.read(config_file_path)
        self.TRANS_CODE = TRANSACTION_CODES()
        # DRY_RUN=1: audit everything but write nothing (no Mongo log, no Make.com, no Google Chat)
        self.dry_run = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
        if self.dry_run:
            # Results go to a CSV (one row per flag, like the sheet) + one transcript file per call,
            # so an auditor can review the output before anything goes live.
            stamp = datetime.now().strftime("%Y%m%d_%H%M")
            base = os.environ.get("DRY_RUN_DIR") or os.path.join(os.path.dirname(self.current_folder), "dry_run_output")
            self.dry_run_dir = os.path.join(base, stamp)
            self.dry_run_csv = os.path.join(self.dry_run_dir, "results.csv")
            os.makedirs(os.path.join(self.dry_run_dir, "transcripts"), exist_ok=True)
            print("*** DRY RUN: nothing is written to Mongo, Make.com or Google Chat ***")
            print(f"*** DRY RUN: results -> {self.dry_run_csv} ***")

    # ********************************************************************************************************
    # Get External IP
    # ********************************************************************************************************

    def _get_external_ping(self):
        """
        Attempts to fetch the outbound IP address up to 5 times with 10 seconds between each try.
        If all 5 attempts fail, it moves on silently.
        Note: Using a third-party service like ipinfo.io is commonly used and acceptable for quickly determining
        a machine's public IP in scripting/automation, though it is not suitable for high-frequency or production-critical code due to rate limiting/reliance on an external service.
        Alternatives include: https://api.ipify.org/, https://ifconfig.me/ip, or similar IP echo services.
        """
        for attempt in range(5):
            try:
                r = requests.Session()
                res = r.get("https://ipinfo.io/ip", verify=False, timeout=10)
                print("Outbound IP:", res.text.strip())
                time.sleep(10)
                return
            except Exception as e:
                print(f"Attempt {attempt+1}: Failed to get external IP ({e})")
                if attempt < 4:
                    time.sleep(10)
        print("Failed to get external IP after 5 attempts, moving on.")



    # ********************************************************************************************************
    # Get General Error List
    # ********************************************************************************************************
    def _get_general_error_list(self):
        prompt = ""
        general_error_list = self.ai_sale_general_error_list.collection.find()
        for error in general_error_list:
            prompt += f"- {error['issue_code']}: {error['issue_name']}\n"
            for check in error["issue_check"]:
                prompt += f"  {check.format(assign_company='Impressions Debt Services')}\n"

        return prompt

    # ********************************************************************************************************
    # Get Recordings With SQL
    # ********************************************************************************************************
    def get_recordings_with_sql(
        self,
        Recordings: RecordingBatchModel,
        from_date_time: datetime,
        to_date_time: datetime,
    ):
        """Get tasks from start_date to end_date"""

        SQL = """SELECT
                        Documents.Name As DocumentName,
                        Documents.DocumentId As DocumentId,
                        Documents.Title As DocumentTitle,
                        Documents.ProfileId As ProfileId,
                        Profiles.FirstName,
                        Profiles.LastName,
                        Companies.Name As SalesCompany,
                        sales.EmployeeId As SalesId,
                        sales.Alias As SalesName,
                        documentupload.EmployeeId As DocumentUploadedById,
                        documentupload.Alias As DocumentUploadedByName,
                        DATEADD(HOUR, -7, Documents.CreatedAt) As DocumentUploadedAt,
                        Profiles.SubmittedDate,
                        Enrollments.TotalBalance,
                        Enrollments.EnrollmentFee,
                        RecordingStatus.Value



                    FROM Documents
                        LEFT JOIN Enrollments ON Enrollments.ProfileId = Documents.ProfileId
                        LEFT JOIN Profiles ON Documents.ProfileId = Profiles.ProfileId
                        LEFT JOIN ProfileAssignees ON Profiles.ProfileId = ProfileAssignees.ProfileId
                            AND ProfileAssignees.AssigneeId = '028F546A-0429-4C9A-B50D-436BFA655075'
                        LEFT JOIN Employees sales ON ProfileAssignees.EmployeeId = sales.EmployeeId
                        LEFT JOIN Companies ON sales.CompanyId = Companies.CompanyId
                        LEFT JOIN Employees documentupload ON Documents.CreatedBy = documentupload.EmployeeId
                        LEFT JOIN ProfileAdditionalStatuses RecordingStatus ON Profiles.ProfileId = RecordingStatus.ProfileId
                            AND RecordingStatus.AdditionalStatusId = '50C25FCA-23E0-4E69-844E-22EDF8E88DA2'
                        LEFT JOIN ProfileAdditionalStatuses WCStatus ON Profiles.ProfileId = WCStatus.ProfileId
                            AND WCStatus.AdditionalStatusId = 'E390DAEA-B84B-42A7-B95B-FE1FAC50F7C3'
                    WHERE Companies.Type = 1
                        AND Documents.Category = 'ce25a439-86de-48c0-aebb-18de5d46ea61'
                        AND Documents.CreatedAt >= ?
                        AND Documents.CreatedAt <= ?
                        AND RecordingStatus.value = 'Uploaded'
                        AND Profiles.Status not in (2,5,11)
                        and Enrollments.TotalBalance is not null 
                        


                """

        fetch_data = self.sql_service.fetchall(SQL, [from_date_time, to_date_time])

        for data in fetch_data:
            document_name = data[0]
            document_id = data[1].lower()
            document_title = data[2]
            profile_id = data[3]
            first_name = data[4]
            last_name = data[5]
            sale_company = data[6]
            sale_employee_id = data[7].lower()
            sale_employee_name = data[8]
            document_uploaded_by_id = data[9].lower()
            document_uploaded_by_name = data[10]
            document_uploaded_at = data[11]
            submitted_date = data[12]
            total_enrolled_balance = data[13]
            enrollment_fee_percentage = data[14]
            Recordings.batch.append(
                RecordingModel(
                    document_name=document_name,
                    document_id=document_id,
                    document_title=document_title,
                    profile_id=profile_id,
                    first_name=first_name,
                    last_name=last_name,
                    sale_company=sale_company,
                    sale_employee_id=sale_employee_id,
                    sale_employee_name=sale_employee_name,
                    document_uploaded_by_id=document_uploaded_by_id,
                    document_uploaded_by_name=document_uploaded_by_name,
                    document_uploaded_at=document_uploaded_at,
                    submitted_date=submitted_date,
                    success=False,
                    duration=0,
                    error_code_list=[],
                    # ********  extra fields
                    recording_url="",
                    recording_file_path="",
                    total_enrolled_balance=total_enrolled_balance,
                    enrollment_fee_percentage=enrollment_fee_percentage,
                )
            )
        print("Total Tasks: ", len(Recordings.batch))

    # ********************************************************************************************************
    # Process
    # ********************************************************************************************************

    def process(
        self,
        from_date_time: datetime,
        to_date_time: datetime,
    ):
        # ******** get external IP
        self._get_external_ping()

        # ********  Init Mongo DB
        self.ai_sale_logs = MongoConnect(
            config_file="config.ini",
            config_name="AI_SALE_LOGS",
        )

        self.ai_sale_general_error_list = MongoConnect(
            config_file="config.ini",
            config_name="AI_SALE_GENERAL_ERROR_LIST",
        )

        # # ********  Init transcription Service
        # self.transcribe_service = TranscribeService(
        #     config_file="config.ini", config_name="AWS"
        # )

        # ********  Init CRM API Service
        self.crm_api_service = CrmAPIService(
            config_file="config.ini", config_name="CRM"
        )

        # ********  Init Auditor Service (Deepgram + LLM, replaces the n8n webhook)
        self.auditor_service = AuditorService(config_file="config.ini")
        self.auditor_service.check_access()  # stop now if the OpenAI key/model is wrong

        # ********  Init Validation Service
        self.validation_service = ValidationService()

        # # ********  Init GPT Service
        # self.gpt_service = GPTService(config_file="config.ini", config_name="OPENAI")

        # ********  Init Reporting Service
        self.reporting_service = ReportingService()

        # ********  Init SQL
        self.sql_service = SqlConnect(
            config_file="config.ini", config_name="SQL_NEW"
        )
        self.sql_service.init()

        # ********  Init batch model
        recordings = RecordingBatchModel(batch=[])

        # ********  Get Recordings
        # self.crm_api_service.get_recordings(
        #     Recordings=recordings,
        #     from_date_time=from_date_time,
        #     to_date_time=to_date_time,
        # )

        self.get_recordings_with_sql(
            Recordings=recordings, from_date_time=from_date_time, to_date_time=to_date_time)

        print("************************************************************")

        self.handleTask(recordings=recordings)

    # ********************************************************************************************************
    # Mongo log helpers
    # ********************************************************************************************************
    def _mark_failed(self, recording: RecordingModel, error_message: str, detail: str):
        recording.success = False
        recording.duration = 0
        recording.transcript = None
        recording.error_code_list = [
            {
                "error_code": "N/A",
                "error_message": error_message,
                "error_reference": [{
                    "time_occurred": "00:00",
                    "entity": "recording",
                    "transcript": "",
                    "detail": detail,
                }],
            }
        ]

    DRY_RUN_COLUMNS = [
        "document_name", "document_id", "profile_id", "client_name", "sales_employee", "sales_company",
        "document_uploaded_at", "duration_min", "result", "error_code", "error_message",
        "time_occurred", "verbatim", "details", "transcript_file",
    ]

    def _write_dry_run_rows(self, recording: RecordingModel):
        """One CSV row per flag (or one 'No Issue' row), same idea as the Make.com sheet."""
        transcript_file = ""
        if recording.transcript:
            text = recording.transcript
            try:
                text = base64.b64decode(text, validate=True).decode("utf-8")
            except Exception:
                pass  # already plain text
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", recording.document_name)
            transcript_file = os.path.join("transcripts", f"{safe}.txt")
            with open(os.path.join(self.dry_run_dir, transcript_file), "w", encoding="utf-8") as f:
                f.write(text)

        base = {
            "document_name": recording.document_name,
            "document_id": recording.document_id,
            "profile_id": recording.profile_id,
            "client_name": f"{recording.first_name} {recording.last_name}",
            "sales_employee": recording.sale_employee_name,
            "sales_company": recording.sale_company,
            "document_uploaded_at": str(recording.document_uploaded_at),
            "duration_min": round((recording.duration or 0) / 60, 1),
            "result": "PASS" if recording.success else "FAIL",
            "transcript_file": transcript_file,
        }
        rows = []
        for e in recording.error_code_list or []:
            for ref in e.get("error_reference") or [{}]:
                rows.append({**base, "error_code": e.get("error_code"), "error_message": e.get("error_message"),
                             "time_occurred": ref.get("time_occurred", ""), "verbatim": ref.get("transcript", ""),
                             "details": ref.get("detail", "")})
        if not rows:
            rows.append({**base, "error_code": "200", "error_message": "No Issue",
                         "time_occurred": "", "verbatim": "", "details": ""})

        new_file = not os.path.exists(self.dry_run_csv)
        # utf-8-sig so Excel opens it with the right characters
        with open(self.dry_run_csv, "a", newline="", encoding="utf-8-sig" if new_file else "utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=self.DRY_RUN_COLUMNS)
            if new_file:
                writer.writeheader()
            writer.writerows(rows)

    def _save_log(self, recording: RecordingModel):
        if self.dry_run:
            codes = [e.get("error_code") for e in (recording.error_code_list or [])]
            print(f"   [DRY RUN] would log to Mongo: success={recording.success} duration={recording.duration} codes={codes}")
            for e in recording.error_code_list or []:
                for ref in e.get("error_reference") or []:
                    quote = str(ref.get("transcript") or "").replace("\n", "\n            ")
                    print(f"      {e.get('error_code')} @{ref.get('time_occurred')}: {quote[:600]}")
                    print(f"         why: {str(ref.get('detail') or '')[:300]}")
            try:
                self._write_dry_run_rows(recording)
            except Exception as ex:  # the review file must never stop the run
                print(f"   [DRY RUN] couldn't write the review file: {ex}")
            return
        document = {
            "document_name": recording.document_name,
            "document_id": recording.document_id,
            "document_title": recording.document_title,
            "profile_id": recording.profile_id,
            "first_name": recording.first_name,
            "last_name": recording.last_name,
            "sale_company": recording.sale_company,
            "sale_employee_id": recording.sale_employee_id,
            "sale_employee_name": recording.sale_employee_name,
            "document_uploaded_by_id": recording.document_uploaded_by_id,
            "document_uploaded_by_name": recording.document_uploaded_by_name,
            "document_uploaded_at": recording.document_uploaded_at,
            "success": recording.success,
            "duration": recording.duration,
            "transcript": recording.transcript,
            "error_code_list": recording.error_code_list,
            "created_at": datetime.now(pytz.utc),
            "modified_at": datetime.now(pytz.utc),
        }
        self.ai_sale_logs.collection.insert_one(document=document)

    # ********************************************************************************************************
    # Solo Handling
    # ********************************************************************************************************
    def handling(self, recording: RecordingModel, general_error_list: str):
        # ********  Check existing in mongo
        if self.ai_sale_logs.collection.find_one(
            {"document_id": recording.document_id}
        ):
            return self.TRANS_CODE.GENERAL.ERROR_CODE.X100

        # ******** validate audio file
        if not self.validation_service.valid_audio_file(
            file_path=recording.document_name
        ):
            self._mark_failed(
                recording,
                error_message=self.TRANS_CODE.GENERAL.ERROR_CODE.F101,
                detail="File Uploaded Is Not An Audio File",
            )
            self._save_log(recording)
            return self.TRANS_CODE.GENERAL.ERROR_CODE.F101

        # ********  Get Recording URL
        print("   -> Fetching recording URL and computing settlement figures...")
        recording.recording_url = self.crm_api_service.get_recordings_url(
            document_id=recording.document_id
        )

        # ********  Calculate Weight Percentage + Estimated Pay Off Amount
        recording.weight_percentage = self.crm_api_service.calculate_weight_percentage(
            profile_id=recording.profile_id
        )
        recording.estimated_pay_off_amount = self.crm_api_service.calculate_estimated_pay_off_amount(
            recording=recording
        )

        # ********  Transcribe + compliance audit (in code - replaces the n8n webhook)
        # Transient errors (network, rate limits) are NOT caught here: they bubble up to
        # handleTask, which sends a failure alert, and the recording is retried next run.
        try:
            result = self.auditor_service.process(recording=recording)
        except AuditPermanentError as e:
            print(f"   -> Recording can't be audited: {e}")
            self._mark_failed(
                recording,
                error_message=self.TRANS_CODE.GENERAL.ERROR_CODE.X101,
                detail=f"Auditor error: {e}",
            )
            self._save_log(recording)
            return self.TRANS_CODE.GENERAL.ERROR_CODE.X101

        recording.error_code_list = result["error_code_list"]
        recording.transcript = result["transcript"]
        recording.duration = result["duration"]
        recording.success = recording.error_code_list == []
        print(
            f"   -> Audit result: {'PASS' if recording.success else 'FAIL'} "
            f"{[e['error_code'] for e in recording.error_code_list]}"
        )

        # ******** log to mongo
        self._save_log(recording)

    # ********************************************************************************************************
    # MAIN HANDLING
    # ********************************************************************************************************
    def handleTask(self, recordings: RecordingBatchModel):
        # ********  Get General Error List
        general_error_list = self._get_general_error_list()

        total = len(recordings.batch)
        for idx, recording in enumerate(recordings.batch, start=1):
            print(
                f"\n===== [{idx}/{total}] Processing {recording.document_name} "
                f"({recording.document_id}) ====="
            )
            try:
                # ********  Handling
                Action = self.handling(
                    recording=recording, general_error_list=general_error_list
                )

                # get profile info
                profile_info = self.crm_api_service.get_profile_info(
                    profile_id=recording.profile_id
                )
                recording.profile_status = profile_info["statusName"]
                recording.enrolled_date = profile_info["enrolledDate"]

                if Action != self.TRANS_CODE.GENERAL.ERROR_CODE.X100 and self.dry_run:
                    print("   [DRY RUN] skipped Make.com reports")
                elif Action != self.TRANS_CODE.GENERAL.ERROR_CODE.X100:
                    # Send to Gchat for other cases except X100
                    self.reporting_service.push_blank_call_to_make_report(
                        recording=recording)
                    self.reporting_service.push_to_make_report(recording=recording)
                else:
                    # Just print for X100 case
                    print(
                        f"Document {recording.document_id} already exists in mongo")

            except Exception as e:
                # One bad recording must not halt the whole batch:
                # log it, alert to Google Chat, and continue with the next one.
                print(
                    f"Error processing recording {recording.document_id} "
                    f"({recording.document_name}): {str(e)}"
                )
                if not self.dry_run:
                    self.reporting_service.send_failure_alert(
                        recording=recording, error=str(e)
                    )

            print(
                f"------------------------------ [{idx}/{total}] Done "
                "------------------------------"
            )

    # ********************************************************************************************************
    # TESTING Process Check GPT
    # ********************************************************************************************************
    def process_check_gpt(self):
        """
        Process a text file and check its content using GPT for testing
        Args:
            file_path (str): Path to the text file to process
        """
        print("\n============================= START  ===============================")

        # ********  Init Mongo DB
        self.ai_sale_logs = MongoConnect(
            config_file="config.ini",
            config_name="AI_SALE_LOGS",
        )

        self.ai_sale_general_error_list = MongoConnect(
            config_file="config.ini",
            config_name="AI_SALE_GENERAL_ERROR_LIST",
        )
        # ********  Init Reporting Service
        self.reporting_service = ReportingService()

        general_error_list = self._get_general_error_list()

        # Create a recording model with the content
        recording = RecordingModel(
            document_name="7823615724d81e942492e34c9da6b27f9de65bd82735748.mp3",
            document_id="",
            document_title="",
            profile_id="",
            first_name="",
            last_name="",
            sale_company="",
            sale_employee_id="",
            sale_employee_name="",
            document_uploaded_by_id="",
            document_uploaded_by_name="",
            document_uploaded_at="",
            success=True,
            duration=100,
            transcript="",
            error_code_list=[],
            created_at=datetime.now(pytz.utc),
            modified_at=datetime.now(pytz.utc),
            recording_file_path="",
            recording_url="",
            file_extension="",
        )

        # Process with GPT
        self.gpt_service = GPTService(
            config_file="config.ini", config_name="OPENAI")
        gpt_response = self.gpt_service.process(
            recording=recording, general_error_list=general_error_list
        )
        gpt_response = json.loads(gpt_response)

        # Print results
        # print(
        #     "\n============================= GPT Analysis Results ==============================="
        # )
        # print(f"Status: {gpt_response['status']}")
        # print("\nError Codes:")
        # for error in gpt_response["error_code_list"]:
        #     print(f"- {error['error_code']}: {error['error_message']}")
        #     print(f"   {error['error_reference']}\n\n")
        # print(
        #     "====================================================================================\n"
        # )

        # get document from mongo by document_id
        document = self.ai_sale_logs.collection.find_one(
            {"document_name": recording.document_name}
        )
        document["error_code_list"] = gpt_response["error_code_list"]
        document["recording_url"] = ""
        document["recording_file_path"] = ""
        document["file_extension"] = ""
        document_final = RecordingModel(**document)

        self.reporting_service.push_to_make_report(recording=document_final)

        return True
