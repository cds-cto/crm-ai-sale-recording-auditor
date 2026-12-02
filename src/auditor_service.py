import argparse
import base64
import configparser
import json
from os import path
from types import SimpleNamespace

from compliance_audit_service import ComplianceAuditService
from deepgram_service import DeepgramAudioError, DeepgramService
from models import RecordingModel


class AuditPermanentError(Exception):
    """This recording can't be audited (e.g. corrupt audio). Log it as failed; don't retry."""


class AuditorService:
    """
    In-code replacement for the n8n "sales-order-audit" webhook
    (https://n8n.srv1027347.hstgr.cloud/webhook/sales-order-audit).

    Same inputs n8n received (file_url, company_name, average_settle_percentage,
    estimated_pay_off_amount, client first/last name - all read from the
    RecordingModel) and the same output n8n returned:

        {"error_code_list": [...], "transcript": "<transcript>", "duration": <seconds>}

    Steps:  1. Deepgram transcribes the recording with speaker labels
            2. The LLM audits the transcript against audit_rules.json

    Errors:
        AuditPermanentError -> recording can't be audited; caller logs it as X101
        any other exception -> transient (network, rate limit); caller should retry next run
    """

    def __init__(self, config_file: str = "config.ini"):
        current_folder = path.dirname(path.abspath(__file__))
        config = configparser.ConfigParser()
        config.read(path.join(current_folder, config_file))

        # The transcript link (api.cdszone.com/.../transcript/{document_id}) reads the stored
        # transcript from Mongo. Legacy records were base64, so base64 is the safe default.
        self.transcript_encoding = (
            config.get("AUDITOR", "TRANSCRIPT_ENCODING", fallback="base64").strip().lower()
        )

        self.transcriber = DeepgramService(config_file=config_file, config_name="DEEPGRAM")
        self.compliance = ComplianceAuditService(config_file=config_file)

    def check_access(self):
        """Verify the OpenAI key/model once at startup (see ComplianceAuditService.check_access)."""
        self.compliance.check_access()

    def process(self, recording: RecordingModel) -> dict:
        # ********  1. Transcribe
        print("   -> Transcribing with Deepgram...")
        try:
            result = self.transcriber.transcribe(
                audio_url=recording.recording_url, file_name=recording.document_name
            )
        except DeepgramAudioError as e:
            raise AuditPermanentError(str(e)) from e
        print(f"   -> Transcribed {len(result.utterances)} utterances, duration {result.duration}s")

        if not result.has_speech:
            return {
                "error_code_list": [self.compliance.no_speech_error()],
                "transcript": None,
                "duration": result.duration,
            }

        # ********  2. Compliance audit
        print(f"   -> Running compliance audit ({self.compliance.model})...")
        error_code_list = self.compliance.audit(
            dialogue=DeepgramService.build_dialogue(result), recording=recording
        )

        transcript_text = DeepgramService.build_transcript_text(result, recording.document_name)
        return {
            "error_code_list": error_code_list,
            "transcript": self._encode(transcript_text),
            "duration": result.duration,
        }

    def _encode(self, text: str) -> str:
        if self.transcript_encoding == "plain":
            return text
        return base64.b64encode(text.encode("utf-8")).decode("utf-8")


# ************************************************************************************************************
# Manual test: audit one recording URL without touching SQL, Mongo, Make.com or Google Chat
#   python src/auditor_service.py "<recording url>" --company "Better Future Finance" \
#       --pct 47 --payoff 39128 --first Jane --last Doe --name call.mp3
# ************************************************************************************************************
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Audit a single sales recording URL")
    parser.add_argument("url")
    parser.add_argument("--company", default="")
    parser.add_argument("--pct", type=int, default=None, help="average settle percentage, e.g. 47")
    parser.add_argument("--payoff", type=float, default=None, help="estimated pay-off amount")
    parser.add_argument("--first", default="")
    parser.add_argument("--last", default="")
    parser.add_argument("--name", default="recording.mp3", help="document name (for the transcript header)")
    args = parser.parse_args()

    test_recording = SimpleNamespace(
        recording_url=args.url,
        document_name=args.name,
        sale_company=args.company,
        weight_percentage=args.pct,
        estimated_pay_off_amount=args.payoff,
        first_name=args.first,
        last_name=args.last,
    )
    auditor = AuditorService()
    output = auditor.process(test_recording)
    if output["transcript"] and auditor.transcript_encoding != "plain":
        output["transcript"] = base64.b64decode(output["transcript"]).decode("utf-8")
    print(json.dumps(output, indent=2, ensure_ascii=False))
