# ******** external import
import configparser
import json
import re
from os import path
from typing import Dict, List

from openai import AuthenticationError, BadRequestError, NotFoundError, OpenAI, PermissionDeniedError


class ComplianceAuditService:
    """
    LLM compliance audit of a diarized sales-call transcript.
    Replaces the audit step that used to run inside the n8n workflow and
    returns error_code_list in the exact shape n8n returned - one entry per occurrence:

        [{"error_code": "E109",
          "error_message": "<rule message from audit_rules.json>",
          "error_reference": [{"time_occurred": "12:34", "entity": "salesperson",
                               "transcript": "<verbatim quote>", "detail": "<why>"}]},
         {"error_code": "E109", ... second occurrence ...}]

    config.ini:
        [OPENAI]  OPENAI_API_KEY, MODEL_NAME   (already used by the legacy GPT path)
        [AUDITOR] LLM_MODEL = <optional override of MODEL_NAME for the audit>
                  REASONING_EFFORT = low | medium | high   (optional, GPT-5/6 models)
                  MAX_OUTPUT_TOKENS = 32000                (optional)
    """

    MAX_REFERENCES_PER_RULE = 5
    REASONING_MODEL_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")

    def __init__(self, config_file: str, rules_file: str = "audit_rules.json"):
        current_folder = path.dirname(path.abspath(__file__))
        config = configparser.ConfigParser()
        config.read(path.join(current_folder, config_file))

        self.model = (
            config.get("AUDITOR", "LLM_MODEL", fallback="").strip()
            or config.get("OPENAI", "MODEL_NAME", fallback="gpt-6.2-astra").strip()
        )
        self.reasoning_effort = config.get("AUDITOR", "REASONING_EFFORT", fallback="").strip()
        self.max_output_tokens = config.getint("AUDITOR", "MAX_OUTPUT_TOKENS", fallback=32000)
        # n8n averaged ~2.5 flags per call; a reviewer can act on one or two clear quotes per rule
        self.MAX_REFERENCES_PER_RULE = config.getint("AUDITOR", "MAX_FLAGS_PER_RULE", fallback=2)
        self.client = OpenAI(
            api_key=config["OPENAI"]["OPENAI_API_KEY"], timeout=600, max_retries=3
        )

        with open(path.join(current_folder, rules_file), "r", encoding="utf-8") as f:
            self.rules_doc = json.load(f)

    # ********************************************************************************************************
    # Public
    # ********************************************************************************************************
    def check_access(self):
        """
        Fail fast, before any recording is transcribed: a bad OpenAI key or a model the key
        can't use would otherwise fail every recording (and spend Deepgram time on each).
        """
        try:
            self.client.models.retrieve(self.model)
        except AuthenticationError as e:
            raise RuntimeError(
                "OpenAI rejected the API key in config.ini [OPENAI] OPENAI_API_KEY - "
                f"create a new key at https://platform.openai.com/api-keys ({e})"
            ) from e
        except NotFoundError as e:
            raise RuntimeError(
                f"OpenAI model '{self.model}' is not available to this API key ({e})"
            ) from e
        except PermissionDeniedError as e:
            # Restricted keys may not be allowed to read model info; the audit call itself may still work
            print(f"   -> Warning: couldn't verify OpenAI model access ({e}); continuing")
        print(f"OpenAI key OK, model '{self.model}' available")

    def audit(self, dialogue: str, recording) -> List[dict]:
        values = self._values(recording)
        rules = self._render_rules(values)
        not_sale = self._render(self.rules_doc["not_sale_recording"], values)

        system_prompt = self._build_system_prompt(rules, not_sale, values)
        codes = [r["code"] for r in rules] + [not_sale["code"]]
        result = self._call_llm(system_prompt, dialogue, codes)

        speaker = result.get("salesperson_speaker", "?")
        print(
            f"   -> Audit done: salesperson={speaker}, "
            f"sale_recording={result.get('is_sale_recording')}, "
            f"raw_violations={len(result.get('violations') or [])}"
        )
        error_code_list = self._to_error_code_list(result, rules, not_sale)
        self._add_context(error_code_list, dialogue, speaker)
        return error_code_list

    def no_speech_error(self) -> dict:
        """Result for a recording where no speech was detected."""
        not_sale = self.rules_doc["not_sale_recording"]
        return {
            "error_code": not_sale["code"],
            "error_message": not_sale["message"],
            "error_reference": [
                {
                    "time_occurred": "0:00",
                    "entity": "recording",
                    "transcript": "",
                    "detail": "No speech detected in the recording.",
                }
            ],
        }

    # ********************************************************************************************************
    # Prompt building
    # ********************************************************************************************************
    @staticmethod
    def _values(recording) -> Dict[str, str]:
        weight = getattr(recording, "weight_percentage", None)
        # weight_percentage is an int, or the string "0 %" when there is no enrolled debt
        pct = int(weight) if isinstance(weight, (int, float)) and weight > 0 else None

        payoff = getattr(recording, "estimated_pay_off_amount", None)
        payoff_txt = f"{payoff:,.2f}" if isinstance(payoff, (int, float)) and payoff > 0 else "N/A"

        client_name = f"{recording.first_name or ''} {recording.last_name or ''}".strip()
        return {
            "company_name": (recording.sale_company or "").strip() or "the sales company",
            "client_name": client_name or "the client",
            "average_settle_percentage": str(pct) if pct is not None else "N/A",
            "max_savings_percentage": str(100 - pct) if pct is not None else "N/A",
            "estimated_pay_off_amount": payoff_txt,
            "_has_settle_percentage": pct is not None,
        }

    @staticmethod
    def _fill(text: str, values: Dict[str, str]) -> str:
        return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), text)

    def _render(self, rule: dict, values: Dict[str, str]) -> dict:
        return {
            "code": rule["code"],
            "message": self._fill(rule["message"], values),
            "checks": [self._fill(c, values) for c in rule.get("checks", [])],
        }

    def _render_rules(self, values: Dict[str, str]) -> List[dict]:
        rules = []
        for rule in self.rules_doc["rules"]:
            rules.append(self._render(rule, values))
        return rules

    def _build_system_prompt(self, rules: List[dict], not_sale: dict, values: Dict[str, str]) -> str:
        ctx = self.rules_doc.get("context", {})
        servicing = ctx.get("servicing_company", "Citizen Debt Services")
        aliases = ", ".join(ctx.get("servicing_company_aliases", []))

        rule_text = "\n".join(
            f"- {r['code']}: {r['message']}\n" + "\n".join(f"  {c}" for c in r["checks"])
            for r in rules
        )
        not_sale_checks = "\n".join(not_sale["checks"])
        if values["_has_settle_percentage"]:
            settle_line = (f"{values['average_settle_percentage']}% of the enrolled debt "
                           f"(maximum realistic savings about {values['max_savings_percentage']}% before fees).")
        else:
            settle_line = "not available for this client."
        payoff = values["estimated_pay_off_amount"]
        payoff_line = f"${payoff}." if payoff != "N/A" else "not available for this client."

        return f"""# Sales Call Compliance Auditor

## Role
You audit recorded sales calls for a debt settlement program serviced by {servicing} (also referred to as: {aliases}).
The salesperson works for the sales company "{values['company_name']}". The client is {values['client_name']}.

## Input
The user message is a diarized transcript. Each line looks like:
[MM:SS] Speaker N: text
Speaker numbers come from automatic diarization and can occasionally be wrong. First work out which speaker is the salesperson
(the one presenting the program, asking budgeting questions, reading disclosures) and which is the client ({values['client_name']}).
Anyone else speaking on behalf of the program (a verification agent, a transferred colleague) counts as the salesperson.

## Client-specific figures
- Pre-quoted average settlement: {settle_line}
- Estimated total payoff (settlements plus fees): {payoff_line}

## Step 1 - Is this a sales recording? ({not_sale['code']})
{not_sale_checks}
If it is NOT a sales recording: set is_sale_recording to false, return exactly one violation with error_code "{not_sale['code']}" quoting the line
that shows what the call really is, and do not evaluate the other rules.

## Step 2 - Evaluate every rule
- Evaluate each rule below independently against the whole transcript. Do not skip any rule.
- Only flag what is actually said in the transcript, or a required disclosure that is clearly missing when the topic comes up. Do not flag things that are merely possible.
- Every violation must be backed by the salesperson's own words. If you can't point to a line the salesperson said, don't flag it.
- Flag statements made by the salesperson. Client statements matter only as context (e.g. the client mentions a car loan or a security clearance).
- Indirect or paraphrased claims count (e.g. "hardship bailout program" implies a government program).
- If the salesperson immediately corrects a statement with an accurate one, do not flag it.
- Report each distinct claim once. If the rep repeats the same claim (e.g. "zero interest" several times, or the same coaching
  at each compliance question), flag only the clearest instance. At most {self.MAX_REFERENCES_PER_RULE} violations per rule.
- Only flag clear violations that a compliance reviewer would act on. Skip borderline wording, technicalities and legal fine points.

### Rules
{rule_text}

## Output
Return JSON only, matching the provided schema:
- salesperson_speaker: the speaker label you identified as the salesperson (e.g. "Speaker 1").
- is_sale_recording: true or false.
- violations: one item per occurrence, each with
  - error_code: the rule code
  - time_occurred: the timestamp of the transcript line where it happens, without brackets (e.g. "12:34")
  - entity: "salesperson" or "client"
  - transcript: the SALESPERSON'S OWN WORDS that break the rule, copied verbatim from one transcript line: a complete
    sentence or two (at least 10 words) that a reviewer can understand without listening to the call.
    Never quote only "Yes", "No", "Okay", "Right" or the client's answer. For coaching (F101), quote the rep telling the
    client what to answer (e.g. "on this one you'll just say yes"), not the client saying "Yes". For a missing
    disclosure, quote the line where the topic came up.
  - detail: one or two sentences a reviewer who has NOT heard the call can understand: what the rep said (or failed to
    say) and why that breaks this rule.
Return an empty violations list when the call is compliant.
"""

    # ********************************************************************************************************
    # LLM call
    # ********************************************************************************************************
    @staticmethod
    def _schema(codes: List[str]) -> dict:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["salesperson_speaker", "is_sale_recording", "violations"],
            "properties": {
                "salesperson_speaker": {"type": "string"},
                "is_sale_recording": {"type": "boolean"},
                "violations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["error_code", "time_occurred", "entity", "transcript", "detail"],
                        "properties": {
                            "error_code": {"type": "string", "enum": codes},
                            "time_occurred": {"type": "string"},
                            "entity": {"type": "string", "enum": ["salesperson", "client"]},
                            "transcript": {"type": "string"},
                            "detail": {"type": "string"},
                        },
                    },
                },
            },
        }

    def _call_llm(self, system_prompt: str, dialogue: str, codes: List[str]) -> dict:
        kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": dialogue},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "compliance_audit", "strict": True, "schema": self._schema(codes)},
            },
            # Reasoning models (GPT-5/6) count their reasoning tokens against this budget
            "max_completion_tokens": self.max_output_tokens,
        }
        # Reasoning models (GPT-5/6, o-series) only accept the default temperature
        if not self.model.lower().startswith(self.REASONING_MODEL_PREFIXES):
            kwargs["temperature"] = 0
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort

        try:
            response = self.client.chat.completions.create(**kwargs)
        except BadRequestError as e:
            # Some newer models only accept the default temperature
            if "temperature" not in str(e) or "temperature" not in kwargs:
                raise
            kwargs.pop("temperature")
            response = self.client.chat.completions.create(**kwargs)

        choice = response.choices[0]
        if getattr(choice.message, "refusal", None):
            raise RuntimeError(f"Audit model refused: {choice.message.refusal}")
        if choice.finish_reason == "length":
            raise RuntimeError("Audit model output was cut off (max_completion_tokens reached)")

        return json.loads(choice.message.content)

    # ********************************************************************************************************
    # Output mapping
    # ********************************************************************************************************
    @staticmethod
    def _to_seconds(value: str) -> int:
        parts = re.findall(r"\d+", value or "")
        if not parts:
            return 0
        seconds = 0
        for p in parts[-3:]:
            seconds = seconds * 60 + int(p)
        return seconds

    @classmethod
    def _normalize_time(cls, value: str) -> str:
        """'[02:05]' / '02:05' -> '2:05'; '1:02:05' stays '1:02:05' (n8n style)."""
        total = cls._to_seconds(value)
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

    def _reference(self, v: dict) -> dict:
        return {
            "time_occurred": self._normalize_time(v.get("time_occurred", "")),
            "entity": v.get("entity") or "salesperson",
            "transcript": (v.get("transcript") or "").strip(),
            "detail": (v.get("detail") or "").strip(),
        }

    def _to_error_code_list(self, result: dict, rules: List[dict], not_sale: dict) -> List[dict]:
        """
        One entry per occurrence, each with a single error_reference - the same shape
        n8n returned, so Make.com writes one sheet row per violation as before.
        """
        violations = result.get("violations") or []

        # Not a sales call -> only F100
        if result.get("is_sale_recording") is False:
            refs = [self._reference(v) for v in violations if v.get("error_code") == not_sale["code"]]
            if not refs:
                refs = [{"time_occurred": "0:00", "entity": "salesperson", "transcript": "",
                         "detail": "Content does not match a sales call."}]
            return [{"error_code": not_sale["code"], "error_message": not_sale["message"],
                     "error_reference": refs[:1]}]

        messages = {r["code"]: r["message"] for r in rules}
        rule_order = {r["code"]: i for i, r in enumerate(rules)}
        entries: List[dict] = []
        seen = set()
        per_rule: Dict[str, int] = {}
        for v in violations:
            code = (v.get("error_code") or "").strip().upper()
            if code not in messages:
                continue  # unknown code, or F100 on a call the model says IS a sale
            ref = self._reference(v)
            key = (code, ref["time_occurred"], ref["transcript"].lower())
            if key in seen:
                continue  # same quote reported twice for the same rule
            seen.add(key)
            if per_rule.get(code, 0) >= self.MAX_REFERENCES_PER_RULE:
                continue
            per_rule[code] = per_rule.get(code, 0) + 1
            entries.append({"error_code": code, "error_message": messages[code], "error_reference": [ref]})

        # Rule order, then time - like n8n's output
        entries.sort(key=lambda e: (rule_order[e["error_code"]],
                                    self._to_seconds(e["error_reference"][0]["time_occurred"])))
        return entries

    # ********************************************************************************************************
    # Quote context for reviewers
    # ********************************************************************************************************
    SHORT_QUOTE_WORDS = 10
    _LINE = re.compile(r"^\[(\d+(?::\d+){1,2})\] (Speaker \d+): (.*)$")

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9$% ]+", " ", (text or "").lower())).strip()

    @classmethod
    def _parse_dialogue(cls, dialogue: str) -> List[dict]:
        lines = []
        for raw in dialogue.splitlines():
            m = cls._LINE.match(raw.strip())
            if m:
                lines.append({"ts": m.group(1), "sec": cls._to_seconds(m.group(1)),
                              "speaker": m.group(2), "text": m.group(3).strip()})
        return lines

    def _add_context(self, error_code_list: List[dict], dialogue: str, salesperson: str):
        """
        A quote like "Yes." means nothing to a reviewer. When a quote is short, or sits on a
        line the salesperson didn't say, replace it with the whole transcript line (plus the
        line before it when this one is the client's or is itself short), labelled Rep/Client,
        so the flag can be judged without the recording.
        Also takes the time from the matched transcript line.
        """
        lines = self._parse_dialogue(dialogue)
        if not lines:
            return
        if salesperson not in {l["speaker"] for l in lines}:
            salesperson = None  # model didn't name a real speaker: no Rep/Client labels
        label = lambda sp: f"Rep ({sp})" if sp == salesperson else f"Client ({sp})" if salesperson else sp

        for entry in error_code_list:
            for ref in entry.get("error_reference") or []:
                quote = ref.get("transcript") or ""
                nq = self._norm(quote)
                if not nq:
                    continue
                target = self._to_seconds(ref.get("time_occurred", ""))
                quote_short = len(nq.split()) < self.SHORT_QUOTE_WORDS
                # the line containing the quote: an exact match first, then the closest to the reported time.
                # A short quote ("yes") appears all over a call, so it must also be near the reported time.
                hits = [i for i, l in enumerate(lines) if nq[:60] in self._norm(l["text"])]
                if quote_short:
                    hits = [i for i in hits if abs(lines[i]["sec"] - target) <= 90]
                idx = min(hits, key=lambda i: (self._norm(lines[i]["text"]) != nq,
                                               abs(lines[i]["sec"] - target))) if hits else None
                if idx is None:
                    near = [i for i, l in enumerate(lines) if abs(l["sec"] - target) <= 90]
                    if not near or not quote_short:
                        continue  # can't place it reliably; keep the model's quote as is
                    idx = min(near, key=lambda i: abs(lines[i]["sec"] - target))
                line = lines[idx]
                ref["time_occurred"] = self._normalize_time(line["ts"])

                if not quote_short:
                    continue  # a full quote speaks for itself
                not_rep = bool(salesperson) and line["speaker"] != salesperson
                parts = []
                # the line before only helps when this line is the client's or is itself short
                line_short = len(self._norm(line["text"]).split()) < self.SHORT_QUOTE_WORDS
                if idx > 0 and (not_rep or line_short):
                    prev = lines[idx - 1]
                    parts.append(f"[{self._normalize_time(prev['ts'])}] {label(prev['speaker'])}: "
                                 f"{'...' if len(prev['text']) > 300 else ''}{prev['text'][-300:]}")
                parts.append(f"[{self._normalize_time(line['ts'])}] {label(line['speaker'])}: "
                             f"{line['text'][:400]}{'...' if len(line['text']) > 400 else ''}")
                ref["transcript"] = "\n".join(parts)
