"""Asynchronous Amazon Textract document-analysis transform."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Self, cast

import structlog
from pydantic import Field, ValidationInfo, field_validator, model_validator

from elspeth.contracts import CallType, Determinism, RunMode
from elspeth.contracts.audit import NodeState, NodeStateCompleted, NodeStateFailed
from elspeth.contracts.audit_protocols import PluginAuditWriter
from elspeth.contracts.aws_s3 import S3_MAX_KEY_BYTES, validate_relative_s3_path
from elspeth.contracts.aws_textract import (
    TEXTRACT_PRIVATE_BINDING_OPTION_NAMES,
    TEXTRACT_PROFILED_AUDIT_SAFE_OPTION_NAMES,
    TextractProfiledAuditIdentity,
    textract_profiled_binding_fingerprint,
)
from elspeth.contracts.batch_runtime import BatchCompletionSink
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.contexts import LifecycleContext, TransformContext
from elspeth.contracts.contract_propagation import narrow_contract_to_output
from elspeth.contracts.enums import AuditCharacteristic
from elspeth.contracts.errors import (
    AuditIntegrityError,
    BatchDeliveryTimeout,
    BucketRegionRetryableError,
    BucketRegionVerificationEvidence,
    EarlierReleaseTransformVerdictError,
    FrameworkBugError,
    LimiterWaitExceeded,
    PluginRetryableError,
    TransformErrorCategory,
    TransformErrorReason,
    VerifiedDocumentRetryableError,
)
from elspeth.contracts.events import TelemetryEvent
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.limiter_wait import LimiterWaitClock, exclude_limiter_waits
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_capabilities import ContentTrust, WebConfigAuthority
from elspeth.contracts.schema import FieldDefinition
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.data_flow.serialization import read_node_error
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.batching import BatchTransformMixin, OutputPort
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.config_content import reject_duplicate_json_object_members
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.row_time_limit import RowTimeLimit
from elspeth.plugins.infrastructure.telemetry import make_warn_telemetry_before_start
from elspeth.plugins.transforms.aws.replay_sdk import DeferredAWSClient, ReplayOnlySDK
from elspeth.plugins.transforms.aws.textract_bucket_region import (
    S3_HEAD_BUCKET_SDK_ALLOWANCE_SECONDS,
    BucketRegionCoordinator,
    BucketRegionProof,
    BucketRegionUnverifiedError,
    BucketRegionVerification,
    HeadBucketClient,
    S3HeadBucketSDKClient,
    build_s3_head_bucket_sdk_client,
)
from elspeth.plugins.transforms.aws.textract_client import (
    StartAnalysisReceipt,
    TextractClient,
    TextractIdempotencyInvariantError,
    TextractPoll,
    TextractResponseError,
    TextractSDKClient,
    TextractServiceError,
    build_textract_sdk_client,
)
from elspeth.plugins.transforms.aws.textract_config_shared import (
    FACET_NAMES,
    FEATURE_TYPES,
    AuthMode,
    FeatureType,
    TextractExtractFields,
    TextractQueryConfig,
    require_non_whitespace,
    textract_created_output_fields,
    validate_textract_credential_fields,
)
from elspeth.plugins.transforms.aws.textract_regions import TEXTRACT_INVARIANT_PROBE_REGION, TEXTRACT_REGIONS
from elspeth.plugins.transforms.aws.textract_result import (
    NormalizedTextractResult,
)

_BUCKET_PATTERN = re.compile(r"^[0-9A-Za-z.\-_]*$")
_SURROGATE_PATTERN = re.compile("[\ud800-\udfff]")
_TEXTRACT_SDK_TIMEOUT_HEADROOM_SECONDS = 90.0
# Poll-sleep slice: the plugin waits on the engine's shutdown event and
# re-checks its private close() event at least this often.
_SHUTDOWN_WAIT_SLICE_SECONDS = 0.25

# Hard ceilings on what an author may configure. Each row holds the shared
# execution worker until its job reaches a terminal status or the poll deadline
# passes, and retains the whole result in memory, so these may be lowered but
# never raised; the defaults sit at the ceilings.
MAX_POLL_TIMEOUT_SECONDS = 3600.0
MAX_BATCH_WAIT_TIMEOUT_SECONDS = 3900.0
MAX_RESULT_PAGES = 1000
MAX_BLOCKS = 200_000
MAX_RESULT_BYTES = 50_000_000

# Textract raises InvalidS3ObjectException whenever it cannot READ the object —
# it does not distinguish authorization failures from missing or corrupt files.
# In scoped deployments the most common cause is an object outside the S3 read
# prefix granted to the runtime role, so classify it with an access-scope hint
# rather than letting operators suspect the document itself.
_S3_OBJECT_UNREADABLE_CODE = "InvalidS3ObjectException"
_S3_OBJECT_UNREADABLE_CAUSE = "s3_object_unreadable"
_S3_OBJECT_UNREADABLE_HINT = (
    "Amazon Textract could not read the S3 object. Most commonly the object is outside the "
    "S3 read scope granted to the pipeline's AWS role (check the role's s3:GetObject prefix "
    "against the document's bucket/key and, when version_field is configured, its "
    "s3:GetObjectVersion permission); it can also mean the object does not exist or is stored "
    "in a different region than the Textract endpoint. Verify access scope before suspecting "
    "a corrupt or unsupported file."
)

logger = structlog.get_logger(__name__)
_warn_telemetry_before_start = make_warn_telemetry_before_start(logger)


class AWSTextractDocumentAnalysisConfig(TransformDataConfig):
    """Validated public configuration for asynchronous S3 document analysis."""

    region: str = Field(min_length=1, max_length=64, description="AWS region containing the S3 object and Textract endpoint.")
    auth_mode: AuthMode = Field(
        default="default_chain",
        description="Use boto3's default credential chain or credentials resolved from ELSPETH secret references.",
    )
    aws_access_key_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        repr=False,
        description="Resolved AWS access-key identifier; accepted only with auth_mode secret_refs.",
        json_schema_extra={"elspeth_secret_config": True},
    )
    aws_secret_access_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        repr=False,
        description="Resolved AWS secret access key; accepted only with auth_mode secret_refs.",
        json_schema_extra={"elspeth_secret_config": True},
    )
    aws_session_token: str | None = Field(
        default=None,
        min_length=1,
        max_length=16384,
        repr=False,
        description="Optional resolved AWS session token for temporary secret_refs credentials.",
        json_schema_extra={"elspeth_secret_config": True},
    )

    bucket: str | None = Field(
        default=None,
        description="Static S3 bucket holding every document; mutually exclusive with bucket_field.",
    )
    key_prefix: str | None = Field(
        default=None,
        description="Canonical relative prefix joined ahead of each row's object key; requires the static bucket option.",
    )
    bucket_field: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="Input row field containing the S3 bucket name; mutually exclusive with the static bucket option.",
    )
    key_field: str = Field(min_length=1, max_length=256, description="Input row field containing the S3 object key.")
    version_field: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="Optional input row field containing an S3 object version.",
    )
    feature_types: list[FeatureType] = Field(
        min_length=1,
        max_length=5,
        description="Unique Textract analysis features selected from TABLES, FORMS, QUERIES, SIGNATURES, and LAYOUT.",
    )
    queries: list[TextractQueryConfig] = Field(
        default_factory=list,
        max_length=30,
        description="Textract query definitions; configured together with the QUERIES feature.",
    )

    text_field: str | None = Field(default=None, description="Optional output field for page-ordered LINE text.")
    page_count_field: str | None = Field(default=None, description="Optional output field for the validated document page count.")
    metadata_field: str | None = Field(default=None, description="Optional output field for bounded Textract job metadata.")
    extract: TextractExtractFields = Field(
        default_factory=TextractExtractFields,
        description="Optional mappings from normalized document facets to output row fields.",
    )
    result_field: str | None = Field(default=None, description="Optional output field for the bounded provider-shaped aggregate.")

    poll_interval_seconds: float = Field(default=1.0, gt=0, description="Initial delay between non-terminal job-status polls.")
    poll_backoff_multiplier: float = Field(default=1.5, ge=1, description="Multiplier applied to successive job-status poll delays.")
    poll_max_interval_seconds: float = Field(default=10.0, gt=0, description="Maximum delay between job-status polls.")
    poll_timeout_seconds: float = Field(
        default=MAX_POLL_TIMEOUT_SECONDS,
        gt=0,
        le=MAX_POLL_TIMEOUT_SECONDS,
        description=(
            "Total submit-through-terminal-status deadline in seconds; transient poll failures are retried in place "
            "within it, and reaching it is a permanent poll_timeout row error."
        ),
    )
    batch_wait_timeout_seconds: float = Field(
        default=MAX_BATCH_WAIT_TIMEOUT_SECONDS,
        gt=0,
        le=MAX_BATCH_WAIT_TIMEOUT_SECONDS,
        description="Maximum engine wait for one pipelined document row.",
    )
    max_result_pages: int = Field(
        default=MAX_RESULT_PAGES,
        gt=0,
        le=MAX_RESULT_PAGES,
        description="Maximum GetDocumentAnalysis result pages retained for one document.",
    )
    max_blocks: int = Field(default=MAX_BLOCKS, gt=0, le=MAX_BLOCKS, description="Maximum combined Textract block count for one document.")
    max_result_bytes: int = Field(
        default=MAX_RESULT_BYTES, gt=0, le=MAX_RESULT_BYTES, description="Maximum canonical JSON bytes retained for one document result."
    )

    @field_validator(
        "poll_interval_seconds",
        "poll_backoff_multiplier",
        "poll_max_interval_seconds",
        "poll_timeout_seconds",
        "batch_wait_timeout_seconds",
    )
    @classmethod
    def _finite_timing(cls, value: float, info: ValidationInfo) -> float:
        if not math.isfinite(value):
            field_name = info.field_name or "timing value"
            raise ValueError(f"{field_name} must be finite")
        return value

    @field_validator("region")
    @classmethod
    def _region(cls, value: str) -> str:
        if value not in TEXTRACT_REGIONS:
            raise ValueError("region must be a supported Amazon Textract region")
        return value

    @field_validator("bucket")
    @classmethod
    def _static_bucket(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not 3 <= len(value) <= 255 or _BUCKET_PATTERN.fullmatch(value) is None:
            raise ValueError("bucket must be a well-formed S3 bucket name")
        return value

    @field_validator("key_prefix")
    @classmethod
    def _key_prefix(cls, value: str | None) -> str | None:
        if value is None:
            return None
        validated = validate_relative_s3_path(value, field_name="key_prefix")
        if len(validated.encode("utf-8")) > S3_MAX_KEY_BYTES - 2:
            raise ValueError("key_prefix must leave room for a relative S3 object key")
        return validated

    @field_validator("bucket_field", "key_field", "version_field", "text_field", "page_count_field", "metadata_field", "result_field")
    @classmethod
    def _field_name(cls, value: str | None, info: ValidationInfo) -> str | None:
        field_name = info.field_name or "field"
        return require_non_whitespace(value, field_name=field_name)

    @field_validator("feature_types")
    @classmethod
    def _features(cls, value: list[FeatureType]) -> list[FeatureType]:
        if any(feature not in FEATURE_TYPES for feature in value):
            raise ValueError(f"feature_types must use only {sorted(FEATURE_TYPES)}")
        if len(set(value)) != len(value):
            raise ValueError("feature_types must not contain duplicates")
        return value

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        for facet_name in FACET_NAMES:
            require_non_whitespace(getattr(self.extract, facet_name), field_name=f"extract.{facet_name}")

        if self.bucket is not None and self.bucket_field is not None:
            raise ValueError("bucket and bucket_field are mutually exclusive document-location modes")
        if self.bucket is None and self.bucket_field is None:
            raise ValueError("one of bucket or bucket_field is required to locate documents")
        if self.key_prefix is not None and self.bucket is None:
            raise ValueError("key_prefix requires the static bucket option")

        has_queries = bool(self.queries)
        has_query_feature = "QUERIES" in self.feature_types
        if has_queries != has_query_feature:
            raise ValueError("queries and the QUERIES feature must be configured together")

        validate_textract_credential_fields(
            auth_mode=self.auth_mode,
            aws_access_key_id=self.aws_access_key_id,
            aws_secret_access_key=self.aws_secret_access_key,
            aws_session_token=self.aws_session_token,
        )

        if self.poll_max_interval_seconds < self.poll_interval_seconds:
            raise ValueError("poll_max_interval_seconds must be >= poll_interval_seconds")

        names = self.all_output_field_names()
        if not names:
            raise ValueError(
                "At least one output target must be configured: text_field, page_count_field, metadata_field, result_field, or extract"
            )
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"Duplicate output field names: {duplicates}. Each output field must be unique")
        return self

    def configured_output_fields(self) -> dict[str, str]:
        """Map configured normalized facet names to their output-row fields."""
        return {facet_name: field_name for facet_name in FACET_NAMES if (field_name := getattr(self.extract, facet_name)) is not None}

    def all_output_field_names(self) -> list[str]:
        """Return every configured output row field in stable projection order."""
        names = [name for name in (self.text_field, self.page_count_field, self.metadata_field, self.result_field) if name is not None]
        names.extend(self.configured_output_fields().values())
        return names

    @property
    def declared_input_fields(self) -> frozenset[str]:
        fields = {self.key_field}
        if self.bucket_field is not None:
            fields.add(self.bucket_field)
        if self.version_field is not None:
            fields.add(self.version_field)
        return super().declared_input_fields | frozenset(fields)


@dataclass(frozen=True, slots=True)
class _SourceRow:
    """Non-deterministic decisions recorded on a source Textract row."""

    flight_id: str
    poll_timed_out: bool
    delivery_timed_out: bool = False


class AWSTextractDocumentAnalysis(BaseTransform, BatchTransformMixin):
    """Enrich S3 document references through asynchronous Amazon Textract analysis."""

    # bucket_field/key_field/version_field are INPUT columns; these four are
    # "Optional output field for ..." per their own config descriptions.
    output_naming_config_keys = frozenset({"text_field", "page_count_field", "metadata_field", "result_field"})
    name = "aws_textract_document_analysis"
    declares_all_new_fields = True
    determinism = Determinism.EXTERNAL_CALL
    plugin_version = "2.0.0"
    source_file_hash: str | None = "sha256:d167b2791b9960d6"
    config_model = AWSTextractDocumentAnalysisConfig
    passes_through_input = True
    content_trust = ContentTrust.UNTRUSTED
    creates_tokens = False
    audit_characteristics = frozenset({AuditCharacteristic.CREDENTIALS})
    capability_tags = ("aws", "textract", "document", "ocr", "enrichment")
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED

    usage_when_to_use = (
        "Use when each row names a document already stored in S3 and you need asynchronous Textract "
        "OCR, forms, tables, queries, signatures, or layout enrichment. The runtime identity needs S3 read "
        "scope, and extracted remote content remains untrusted before LLM consumption."
    )
    usage_when_not_to_use = (
        "Not for inline bytes, document URLs, or synchronous low-latency analysis. For managed-blob documents "
        "up to 5 MiB (single-page for PDF), use aws_textract_inline_analysis; this plugin requires S3 "
        "staging, or pdf_rasterize a multipage PDF to stay synchronous."
    )
    example_use = (
        "transform:\n"
        "  plugin: aws_textract_document_analysis\n"
        "  options:\n"
        "    region: ap-southeast-2\n"
        "    auth_mode: default_chain\n"
        "    bucket_field: document_bucket\n"
        "    key_field: document_key\n"
        "    feature_types: [TABLES, FORMS]\n"
        "    text_field: textract_text\n"
        "    schema: {mode: observed}"
    )

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        return {
            "region": TEXTRACT_INVARIANT_PROBE_REGION,
            "auth_mode": "default_chain",
            "bucket_field": "document_bucket",
            "key_field": "document_key",
            "feature_types": ["FORMS"],
            "text_field": "textract_text",
            "schema": {"mode": "observed"},
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = AWSTextractDocumentAnalysisConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        string_fields = {cfg.key_field}
        if cfg.bucket_field is not None and cfg.bucket is None:
            string_fields.add(cfg.bucket_field)
        if cfg.version_field is not None:
            string_fields.add(cfg.version_field)
        self.declared_string_input_fields = frozenset(string_fields)
        self._cfg = cfg

        self._region = cfg.region
        self._aws_access_key_id = cfg.aws_access_key_id
        self._aws_secret_access_key = cfg.aws_secret_access_key
        self._aws_session_token = cfg.aws_session_token
        self._static_bucket = cfg.bucket
        self._key_prefix = cfg.key_prefix
        self._bucket_field = cfg.bucket_field
        self._key_field = cfg.key_field
        self._version_field = cfg.version_field
        self._feature_types = tuple(sorted(cfg.feature_types))
        self._query_requests: tuple[Mapping[str, Any], ...] = tuple(
            MappingProxyType(
                {
                    "text": query.text,
                    "alias": query.alias,
                    "pages": tuple(query.pages),
                }
            )
            for query in cfg.queries
        )
        self._text_field = cfg.text_field
        self._page_count_field = cfg.page_count_field
        self._metadata_field = cfg.metadata_field
        self._result_field = cfg.result_field
        self._facet_fields = cfg.configured_output_fields()
        self._poll_interval_seconds = cfg.poll_interval_seconds
        self._poll_backoff_multiplier = cfg.poll_backoff_multiplier
        self._poll_max_interval_seconds = cfg.poll_max_interval_seconds
        self._poll_timeout_seconds = cfg.poll_timeout_seconds
        self._max_result_pages = cfg.max_result_pages
        self._max_blocks = cfg.max_blocks
        self._max_result_bytes = cfg.max_result_bytes
        self._effective_batch_wait_timeout_seconds = max(
            float(cfg.batch_wait_timeout_seconds),
            float(cfg.poll_timeout_seconds) + S3_HEAD_BUCKET_SDK_ALLOWANCE_SECONDS + _TEXTRACT_SDK_TIMEOUT_HEADROOM_SECONDS,
        )

        self.declared_output_fields = frozenset(cfg.all_output_field_names())
        self._created_output_fields = textract_created_output_fields(
            text_field=cfg.text_field,
            page_count_field=cfg.page_count_field,
            metadata_field=cfg.metadata_field,
            result_field=cfg.result_field,
            facet_fields=tuple(self._facet_fields.values()),
        )
        self._reject_input_options_naming_created_fields(
            {
                "bucket_field": cfg.bucket_field,
                "key_field": cfg.key_field,
                "version_field": cfg.version_field,
            }
        )
        self.input_schema, self.output_schema = self._create_schemas(
            cfg.schema_config,
            "AWSTextractDocumentAnalysis",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(cfg.schema_config)

        self._profiled_audit_identity: TextractProfiledAuditIdentity | None = None
        self._recorder: PluginAuditWriter | None = None
        self._run_id = ""
        self._node_id = ""
        self._telemetry_emit: Callable[[TelemetryEvent], None] = _warn_telemetry_before_start
        self._limiter: Any = None
        self._sdk_client: TextractSDKClient | None = None
        self._s3_sdk_client: S3HeadBucketSDKClient | None = None
        self._bucket_region_coordinator = BucketRegionCoordinator()
        self._row_clients: dict[str, TextractClient] = {}
        self._row_clients_lock = threading.Lock()
        self._shutdown = threading.Event()
        self._run_shutdown: threading.Event | None = None
        self._run_mode: RunMode | None = None
        self._batch_initialized = False
        self._completion_sink: BatchCompletionSink | None = None

    def _bind_profiled_audit_identity(
        self,
        identity: object,
        *,
        audit_safe_config: object,
    ) -> None:
        """Bind Web-only audit authority without adding a forgeable config field."""
        if not isinstance(identity, TextractProfiledAuditIdentity):
            raise TypeError("profiled Textract audit authority must be a TextractProfiledAuditIdentity")
        if self._profiled_audit_identity is not None:
            raise RuntimeError("profiled Textract audit authority is already bound")
        if type(audit_safe_config) is not dict:
            raise TypeError("profiled Textract audit-safe config must be an exact dict")
        safe_config = cast(dict[str, object], audit_safe_config)
        if set(safe_config) & TEXTRACT_PRIVATE_BINDING_OPTION_NAMES:
            raise ValueError("profiled Textract audit-safe config contains a private binding field")
        if set(safe_config) - TEXTRACT_PROFILED_AUDIT_SAFE_OPTION_NAMES:
            raise ValueError("profiled Textract audit-safe config contains a private binding field")
        if "profile" not in safe_config or safe_config["profile"] != identity.profile_alias:
            raise ValueError("profiled Textract audit-safe config does not match its nominal identity")
        if self._static_bucket is None:
            raise ValueError("profiled Textract audit authority requires the static bucket document-location mode")
        actual_binding_fingerprint = textract_profiled_binding_fingerprint(
            bucket=self._static_bucket,
            region=self._region,
            key_prefix=self._key_prefix,
        )
        if not hmac.compare_digest(identity.binding_fingerprint, actual_binding_fingerprint):
            raise ValueError("profiled Textract executable binding does not match its nominal identity")
        self._profiled_audit_identity = identity
        self.config = dict(safe_config)

    def _audit_location_identity(self, executable_key: str | None) -> Mapping[str, str] | None:
        identity = self._profiled_audit_identity
        if identity is None:
            return None
        projected: dict[str, str] = {"profile": identity.profile_alias}
        if executable_key is not None:
            relative_key = executable_key
            if self._key_prefix is not None:
                relative_key = executable_key.removeprefix(f"{self._key_prefix}/")
            projected["key"] = relative_key
        return projected

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The configured output targets, typed as ``NormalizedTextractResult`` fixes them (ADR-050)."""
        return self._created_output_fields

    def on_start(self, ctx: LifecycleContext) -> None:
        super().on_start(ctx)
        if ctx.landscape is None:
            raise FrameworkBugError("Amazon Textract transform requires Landscape audit recording")
        node_id = ctx.node_id if ctx.node_id is not None else self.node_id
        if node_id is None:
            raise FrameworkBugError("Amazon Textract transform requires a node_id before startup")
        self._recorder = ctx.landscape
        self._run_id = ctx.run_id
        self._node_id = node_id
        self._telemetry_emit = ctx.telemetry_emit
        self._limiter = ctx.rate_limit_registry.get_limiter(self.name) if ctx.rate_limit_registry is not None else None
        # A fresh private event per start: close() sets it, so a restarted
        # instance must not inherit the previous run's stop. The engine's
        # event is only ever read.
        self._shutdown = threading.Event()
        self._run_shutdown = ctx.shutdown_event
        self._run_mode = ctx.run_mode
        self._bucket_region_coordinator = BucketRegionCoordinator()
        created_s3 = False
        created_textract = False
        if ctx.run_mode is RunMode.REPLAY:
            if self._s3_sdk_client is None:
                self._s3_sdk_client = ReplayOnlySDK()
            if self._sdk_client is None:
                self._sdk_client = ReplayOnlySDK()
            return
        if ctx.run_mode is RunMode.VERIFY:
            if self._s3_sdk_client is None:
                self._s3_sdk_client = DeferredAWSClient(
                    lambda: build_s3_head_bucket_sdk_client(
                        region=self._region,
                        aws_access_key_id=self._aws_access_key_id,
                        aws_secret_access_key=self._aws_secret_access_key,
                        aws_session_token=self._aws_session_token,
                    )
                )
            if self._sdk_client is None:
                self._sdk_client = DeferredAWSClient(
                    lambda: build_textract_sdk_client(
                        region=self._region,
                        aws_access_key_id=self._aws_access_key_id,
                        aws_secret_access_key=self._aws_secret_access_key,
                        aws_session_token=self._aws_session_token,
                    )
                )
            return
        try:
            if self._s3_sdk_client is None:
                self._s3_sdk_client = build_s3_head_bucket_sdk_client(
                    region=self._region,
                    aws_access_key_id=self._aws_access_key_id,
                    aws_secret_access_key=self._aws_secret_access_key,
                    aws_session_token=self._aws_session_token,
                )
                created_s3 = True
            if self._sdk_client is None:
                self._sdk_client = build_textract_sdk_client(
                    region=self._region,
                    aws_access_key_id=self._aws_access_key_id,
                    aws_secret_access_key=self._aws_secret_access_key,
                    aws_session_token=self._aws_session_token,
                )
                created_textract = True
        except Exception:
            if created_textract and self._sdk_client is not None:
                self._sdk_client.close()
                self._sdk_client = None
            if created_s3 and self._s3_sdk_client is not None:
                self._s3_sdk_client.close()
                self._s3_sdk_client = None
            raise

    @property
    def longest_call_seconds(self) -> float:
        return self._effective_batch_wait_timeout_seconds

    def connect_output(self, output: OutputPort, max_pending: int = 30) -> None:
        if self._batch_initialized:
            raise RuntimeError("connect_output() already called")
        self.init_batch_processing(
            max_pending=max_pending,
            output=output,
            name=self.name,
            max_workers=max_pending,
            batch_wait_timeout=self.longest_call_seconds,
        )
        if isinstance(output, BatchCompletionSink):
            self._completion_sink = output
        self._batch_initialized = True

    def accept(self, row: PipelineRow, ctx: TransformContext) -> None:
        if not self._batch_initialized:
            raise RuntimeError("connect_output() must be called before accept().")
        self.accept_row(row, ctx, self._process_row)

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        del row, ctx
        raise NotImplementedError(f"{self.__class__.__name__} uses row-level pipelining. Use accept() instead of process().")

    def close(self) -> None:
        self._shutdown.set()
        if self._batch_initialized:
            self.shutdown_batch_processing()
        self._bucket_region_coordinator = BucketRegionCoordinator()
        with self._row_clients_lock:
            self._row_clients.clear()
        sdk_client = self._sdk_client
        self._sdk_client = None
        if sdk_client is not None:
            sdk_client.close()
        s3_sdk_client = self._s3_sdk_client
        self._s3_sdk_client = None
        if s3_sdk_client is not None:
            s3_sdk_client.close()
        self._recorder = None
        self._limiter = None

    def _get_row_client(self, state_id: str, *, ctx: TransformContext, token_id: str | None) -> TextractClient:
        with self._row_clients_lock:
            if state_id in self._row_clients:
                return self._row_clients[state_id]
            if self._recorder is None or self._sdk_client is None or not self._run_id:
                raise FrameworkBugError("Amazon Textract transform used before on_start")
            client = TextractClient(
                member_token=ctx.require_member_token(),
                work_item=ctx.require_work_item(),
                execution=self._recorder,
                state_id=state_id,
                run_id=self._run_id,
                telemetry_emit=self._telemetry_emit,
                region=self._region,
                sdk_client=self._sdk_client,
                max_response_bytes=self._max_result_bytes,
                limiter=self._limiter,
                token_id=token_id,
                call_mode_session=ctx.call_mode_session,
            )
            self._row_clients[state_id] = client
            return client

    def _process_row(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        if ctx.state_id is None:
            raise FrameworkBugError("Amazon Textract batch processing requires state_id")
        if ctx.token is None:
            raise FrameworkBugError("Amazon Textract batch processing requires token identity")
        try:
            return self._process_single_with_state(row, ctx.state_id, token_id=ctx.token.token_id, ctx=ctx)
        finally:
            # The row client is created lazily at the SDK call, so a row that
            # was rejected before reaching it never registered one.
            with self._row_clients_lock:
                if ctx.state_id in self._row_clients:
                    del self._row_clients[ctx.state_id]

    def _read_document_location(self, row: PipelineRow) -> tuple[str, str, str | None] | TransformResult:
        if self._static_bucket is not None:
            return self._read_static_bucket_location(row)
        bucket_field = self._bucket_field
        assert bucket_field is not None
        required_fields = (bucket_field, self._key_field)
        for field_name in required_fields:
            if field_name not in row:
                return TransformResult.error({"reason": "missing_field", "field": field_name}, retryable=False)
        if self._version_field is not None and self._version_field not in row:
            return TransformResult.error({"reason": "missing_field", "field": self._version_field}, retryable=False)

        bucket = row[bucket_field]
        key = row[self._key_field]
        version = row[self._version_field] if self._version_field is not None else None
        for field_name, value in ((bucket_field, bucket), (self._key_field, key)):
            if type(value) is not str:
                return TransformResult.error(
                    {"reason": "invalid_input", "field": field_name, "actual_type": type(value).__name__},
                    retryable=False,
                )
        if self._version_field is not None and type(version) is not str:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._version_field, "actual_type": type(version).__name__},
                retryable=False,
            )
        if not 3 <= len(bucket) <= 255 or _BUCKET_PATTERN.fullmatch(bucket) is None:
            return TransformResult.error(
                {"reason": "invalid_input", "field": bucket_field, "error_type": "invalid_s3_bucket"},
                retryable=False,
            )
        # S3 bounds keys in UTF-8 bytes, as the static-bucket branch checks; a
        # lone surrogate has no UTF-8 encoding at all.
        if not key.strip() or "#" in key or _SURROGATE_PATTERN.search(key) is not None or len(key.encode("utf-8")) > S3_MAX_KEY_BYTES:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._key_field, "error_type": "invalid_s3_key"},
                retryable=False,
            )
        if version is not None and (not 1 <= len(version) <= 1024 or not version.strip()):
            assert self._version_field is not None
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._version_field, "error_type": "invalid_s3_version"},
                retryable=False,
            )
        return bucket, key, version

    def _read_static_bucket_location(self, row: PipelineRow) -> tuple[str, str, str | None] | TransformResult:
        assert self._static_bucket is not None
        if self._key_field not in row:
            return TransformResult.error({"reason": "missing_field", "field": self._key_field}, retryable=False)
        if self._version_field is not None and self._version_field not in row:
            return TransformResult.error({"reason": "missing_field", "field": self._version_field}, retryable=False)

        key = row[self._key_field]
        version = row[self._version_field] if self._version_field is not None else None
        if type(key) is not str:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._key_field, "actual_type": type(key).__name__},
                retryable=False,
            )
        if self._version_field is not None and type(version) is not str:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._version_field, "actual_type": type(version).__name__},
                retryable=False,
            )
        try:
            relative_key = validate_relative_s3_path(key, field_name=self._key_field)
        except ValueError:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._key_field, "error_type": "invalid_s3_relative_key"},
                retryable=False,
            )
        executable_key = f"{self._key_prefix}/{relative_key}" if self._key_prefix is not None else relative_key
        if len(executable_key.encode("utf-8")) > S3_MAX_KEY_BYTES or "#" in executable_key:
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._key_field, "error_type": "invalid_s3_key"},
                retryable=False,
            )
        if version is not None and (not 1 <= len(version) <= 1024 or not version.strip()):
            assert self._version_field is not None
            return TransformResult.error(
                {"reason": "invalid_input", "field": self._version_field, "error_type": "invalid_s3_version"},
                retryable=False,
            )
        return self._static_bucket, executable_key, version

    def _client_request_token(
        self,
        *,
        run_id: str,
        node_id: str,
        token_id: str,
        bucket: str,
        key: str,
        version: str | None,
    ) -> str:
        query_identity = canonical_json([dict(query) for query in self._query_requests])
        fields = (
            "elspeth:aws_textract_document_analysis:start",
            self.plugin_version,
            run_id,
            node_id,
            token_id,
            self._region,
            bucket,
            key,
            "0" if version is None else "1",
            "" if version is None else version,
            *self._feature_types,
            query_identity,
        )
        digest = hashlib.sha256()
        for field in fields:
            encoded = field.encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        return digest.hexdigest()

    def _shutdown_requested(self) -> bool:
        """Whether close() (private event) or the engine (run event) asked work to stop.

        The engine's ``ctx.shutdown_event`` is read-only to this plugin:
        close() stops this plugin's workers through the private
        ``_shutdown`` event and never raises the run-wide cancellation signal.
        """
        run_shutdown = self._run_shutdown
        return self._shutdown.is_set() or (run_shutdown is not None and run_shutdown.is_set())

    def _wait_for_shutdown(self, timeout: float) -> bool:
        """Sleep up to ``timeout`` seconds; return True as soon as either stop event is set.

        Waits on the engine event in short slices so a close()-driven private
        stop is also observed promptly without ever writing the engine event.
        """
        deadline = time.monotonic() + timeout
        while not self._shutdown_requested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            wait_on = self._shutdown if self._run_shutdown is None else self._run_shutdown
            if wait_on.wait(timeout=min(remaining, _SHUTDOWN_WAIT_SLICE_SECONDS)):
                return True
        return True

    def _process_single_with_state(
        self, row: PipelineRow, state_id: str, *, ctx: TransformContext, token_id: str | None
    ) -> TransformResult:
        if not self._run_id or not self._node_id or token_id is None:
            raise FrameworkBugError("Amazon Textract processing requires run, node, and token identity")
        if self._shutdown_requested():
            return TransformResult.error({"reason": "shutdown_requested"}, retryable=False)
        location = self._read_document_location(row)
        if isinstance(location, TransformResult):
            return location
        bucket, key, version = location
        replay: _SourceRow | None = None
        try:
            if self._run_mode is RunMode.REPLAY:
                # Finding 3: in replay the source run's leader/follower split
                # comes from the archive, not from which thread wins the lock.
                head_bucket = self._head_bucket_client(state_id=state_id, token_id=token_id, ctx=ctx)
                audit_identity = self._audit_location_identity(None)
                session = ctx.call_mode_session
                if session is None:
                    raise AuditIntegrityError("Textract replay has no call-mode session")
                source_state = session.source_node_state(current_state_id=state_id)
                replay = self._source_row(source_state)
                source_led = head_bucket.source_made_head_bucket_call(bucket, audit_identity=audit_identity)
                if source_led and replay.flight_id != source_state.state_id:
                    raise AuditIntegrityError("Replay HeadBucket leader flight binding differs from its source state")
                if replay.delivery_timed_out and not source_led and replay.flight_id == source_state.state_id:
                    raise AuditIntegrityError("Replay delivery timeout names a leader without a HeadBucket call")
                verification = self._bucket_region_coordinator.verify_replay(
                    bucket,
                    lambda: head_bucket.verify_bucket_region(bucket, audit_identity=audit_identity),
                    source_led=source_led,
                    flight_id=replay.flight_id,
                    current_flight_id=state_id,
                    wait_seconds=S3_HEAD_BUCKET_SDK_ALLOWANCE_SECONDS,
                )
            else:
                verification = self._bucket_region_coordinator.verify(
                    bucket,
                    lambda: self._verify_bucket_region_live(bucket, state_id=state_id, token_id=token_id, ctx=ctx),
                    flight_id=state_id,
                )
        except BucketRegionUnverifiedError as error:
            if replay is not None and replay.delivery_timed_out:
                raise AuditIntegrityError("Replay delivery timeout requires a verified bucket") from error
            if error.retryable:
                # A transient HeadBucket failure (throttle, 5xx, transport) is
                # an engine row retry: the engine reads only a raised
                # PluginRetryableError, never TransformResult.retryable.
                if error.flight_id is None:
                    raise AuditIntegrityError("Retryable HeadBucket outcome lacks a flight binding") from error
                raise BucketRegionRetryableError(code=error.code, flight_id=error.flight_id, inherited=error.inherited) from error
            unverified_reason: TransformErrorReason = {"reason": "bucket_region_unverified", "error_type": error.code}
            if error.flight_id is None:
                raise AuditIntegrityError("HeadBucket outcome lacks a flight binding") from error
            unverified_reason["flight_id"] = error.flight_id
            if error.inherited:
                unverified_reason["cache_status"] = "shared_failure"
            return TransformResult.error(unverified_reason, retryable=False)
        try:
            result = self._process_verified_document(
                row,
                state_id=state_id,
                token_id=token_id,
                bucket=bucket,
                key=key,
                version=version,
                verification=verification,
                ctx=ctx,
                replay=replay,
            )
        except LimiterWaitExceeded as error:
            result = TransformResult.error(error.to_transform_error_reason(), retryable=False)
        except PluginRetryableError as error:
            if replay is not None and replay.delivery_timed_out:
                raise AuditIntegrityError("Replay worker failed after a recorded success") from error
            raise VerifiedDocumentRetryableError(str(error), flight_id=verification.flight_id, status_code=error.status_code) from error
        result = self._with_bucket_region_verification(result, verification)
        replay_timeout = replay is not None and replay.delivery_timed_out
        if replay_timeout and (result.status != "success" or self._completion_sink is None):
            raise AuditIntegrityError("Replay delivery timeout requires a successful worker and a matching waiter")
        # The worker has finished recording every call, but its result can
        # still wait behind another row in the ordered output buffer. Only
        # the engine knows whether this attempt received it in time.
        if result.status == "success" and self._completion_sink is not None:
            self._completion_sink.record_completed_success(
                token_id=token_id, state_id=state_id, flight_id=verification.flight_id, replay_timeout=replay_timeout
            )
        return result

    @staticmethod
    def _source_row(state: NodeState) -> _SourceRow:
        """Read the source row's own flight binding and poll deadline decision."""
        if type(state) is NodeStateCompleted and state.success_reason_json is not None:
            try:
                reason = canonical_json_loads(state.success_reason_json, object_pairs_hook=reject_duplicate_json_object_members)
            except (ValueError, TypeError, RecursionError) as error:
                raise AuditIntegrityError("Source Textract flight binding is malformed") from error
            if type(reason) is not dict:
                raise AuditIntegrityError("Source Textract flight binding is malformed")
        elif type(state) is NodeStateFailed and state.error_json is not None:
            try:
                reason = read_node_error(state.error_json)
            except EarlierReleaseTransformVerdictError:
                raise
            except AuditIntegrityError as error:
                raise AuditIntegrityError("Source Textract flight binding is malformed") from error
        else:
            raise AuditIntegrityError("Source Textract row lacks a recorded HeadBucket flight binding")
        # Every nested container present must be a dict. One without a
        # flight_id key is the pre-fix shape; a present flight_id must be a
        # non-empty str. A pre-fix container never sits beside a binding.
        nested: list[object] = []
        # Delivery fields anywhere along a flight binding require the exact
        # failed-attempt envelope, even if the binding itself looks ordinary.
        delivery_fields = {"decision", "worker_status"}
        has_delivery_fields = not delivery_fields.isdisjoint(reason)
        if "metadata" in reason:
            metadata = reason["metadata"]
            if type(metadata) is not dict:
                raise AuditIntegrityError("Source Textract flight binding is malformed")
            if not delivery_fields.isdisjoint(metadata):
                has_delivery_fields = True
            if "bucket_region_verification" in metadata:
                nested.append(metadata["bucket_region_verification"])
        if "bucket_region_verification" in reason:
            nested.append(reason["bucket_region_verification"])
        if "context" in reason:
            nested.append(reason["context"])
        flight_ids: list[object] = []
        unbound_nested = False
        for container in nested:
            if type(container) is not dict:
                raise AuditIntegrityError("Source Textract flight binding is malformed")
            if not delivery_fields.isdisjoint(container):
                has_delivery_fields = True
            if "flight_id" in container:
                flight_ids.append(container["flight_id"])
            else:
                unbound_nested = True
        if "flight_id" in reason:
            flight_ids.append(reason["flight_id"])
        if not flight_ids:
            raise AuditIntegrityError("Source Textract row lacks a recorded HeadBucket flight binding")
        bindings: list[str] = []
        for flight_id in flight_ids:
            if type(flight_id) is not str or not flight_id:
                raise AuditIntegrityError("Source Textract flight binding is malformed")
            bindings.append(flight_id)
        if unbound_nested:
            raise AuditIntegrityError("Source Textract flight binding is malformed")
        if any(binding != bindings[0] for binding in bindings[1:]):
            raise AuditIntegrityError("Source Textract flight bindings disagree")
        if has_delivery_fields or ("type" in reason and reason["type"] == BatchDeliveryTimeout.__name__):
            decision = BatchDeliveryTimeout(token_id=state.token_id, state_id=state.state_id, flight_id=bindings[0])
            if type(state) is not NodeStateFailed or reason != {
                "exception": BatchDeliveryTimeout.MESSAGE,
                "type": BatchDeliveryTimeout.__name__,
                "context": decision.to_audit_dict(),
            }:
                raise AuditIntegrityError("Source Textract delivery timeout evidence is inconsistent")
            return _SourceRow(flight_id=bindings[0], poll_timed_out=False, delivery_timed_out=True)
        if "type" in reason and reason["type"] == "TimeoutError":
            raise AuditIntegrityError("Source Textract timeout lacks a verified delivery decision")
        poll_timed_out = "reason" in reason and reason["reason"] == "poll_timeout"
        if poll_timed_out and (type(state) is not NodeStateFailed or set(reason) != {"reason", "bucket_region_verification"}):
            raise AuditIntegrityError("Source Textract poll timeout evidence is inconsistent")
        return _SourceRow(flight_id=bindings[0], poll_timed_out=poll_timed_out)

    def _process_verified_document(
        self,
        row: PipelineRow,
        *,
        state_id: str,
        token_id: str,
        bucket: str,
        key: str,
        version: str | None,
        verification: BucketRegionVerification,
        ctx: TransformContext,
        replay: _SourceRow | None,
    ) -> TransformResult:
        if verification.region != self._region:
            return TransformResult.error(
                {
                    "reason": "bucket_region_mismatch",
                    "configured_region": self._region,
                    "observed_region": verification.region,
                },
                retryable=False,
            )
        started_at = time.monotonic()
        client = self._get_row_client(state_id, token_id=token_id, ctx=ctx)
        request_token = self._client_request_token(
            run_id=self._run_id,
            node_id=self._node_id,
            token_id=token_id,
            bucket=bucket,
            key=key,
            version=version,
        )
        source_token_fingerprint: str | None = None
        session = ctx.call_mode_session
        if session is not None:
            source_parent = session.source_parent_identity(
                call_type=CallType.HTTP,
                current_state_id=state_id,
                current_operation_id=None,
            )
            source_token_id = source_parent.source_token_id
            if not source_token_id:
                raise AuditIntegrityError("Textract source call parent has no token identity")
            source_token = self._client_request_token(
                run_id=source_parent.source_run_id,
                node_id=source_parent.source_node_id,
                token_id=source_token_id,
                bucket=bucket,
                key=key,
                version=version,
            )
            source_token_fingerprint = hashlib.sha256(source_token.encode("utf-8")).hexdigest()
        with exclude_limiter_waits() as waits:
            try:
                receipt = client.start_document_analysis(
                    bucket=bucket,
                    key=key,
                    version=version,
                    feature_types=self._feature_types,
                    queries=self._query_requests,
                    client_request_token=request_token,
                    audit_identity=self._audit_location_identity(key),
                    source_client_request_token_fingerprint=source_token_fingerprint,
                )
            except TextractIdempotencyInvariantError as error:
                raise FrameworkBugError("Amazon Textract idempotency invariant failed") from error
            except TextractServiceError as error:
                if error.retryable:
                    # A row retry resubmits with the same deterministic token,
                    # re-attaching to any job this attempt already started.
                    raise PluginRetryableError(
                        f"Amazon Textract StartDocumentAnalysis failed (transient): {error.code}",
                        retryable=True,
                    ) from error
                submit_error: TransformErrorReason = {"reason": "submit_failed", "error_type": "service_error", "code": error.code}
                if error.code == _S3_OBJECT_UNREADABLE_CODE:
                    submit_error["cause"] = _S3_OBJECT_UNREADABLE_CAUSE
                    submit_error["error"] = _S3_OBJECT_UNREADABLE_HINT
                return TransformResult.error(submit_error, retryable=False)
            except TextractResponseError as error:
                submit_reason: TransformErrorCategory = (
                    "result_too_large" if error.category == "response_too_large" else "malformed_response"
                )
                return TransformResult.error({"reason": submit_reason, "error_type": "submit_response"}, retryable=False)

            collected = self._poll_and_collect(
                client, receipt, started_at=started_at, waits=waits, replay=replay, session=session, state_id=state_id, s3_version=version
            )
        if isinstance(collected, TransformResult):
            return collected
        return self._build_enriched_result(row, receipt, collected)

    def _bucket_region_verification_evidence(
        self,
        verification: BucketRegionVerification,
    ) -> BucketRegionVerificationEvidence:
        evidence = BucketRegionVerificationEvidence(
            configured_region=self._region,
            observed_region=verification.region,
            proof_source=verification.source,
            http_status=verification.http_status,
            cache_status=verification.cache_status,
            flight_id=verification.flight_id,
        )
        if verification.provider_code is not None:
            evidence["provider_code"] = verification.provider_code
        return evidence

    def _with_bucket_region_verification(
        self,
        result: TransformResult,
        verification: BucketRegionVerification,
    ) -> TransformResult:
        evidence = self._bucket_region_verification_evidence(verification)
        if result.status == "error":
            assert result.reason is not None
            result.reason["bucket_region_verification"] = evidence
            return result
        assert result.success_reason is not None
        # The only success result this transform builds is
        # `_build_enriched_result`'s, and it always carries `metadata`; a
        # success reason without one is a bug, not a case to paper over.
        result.success_reason["metadata"]["bucket_region_verification"] = evidence
        return result

    def _verify_bucket_region_live(self, bucket: str, *, ctx: TransformContext, state_id: str, token_id: str) -> BucketRegionProof:
        return self._head_bucket_client(state_id=state_id, token_id=token_id, ctx=ctx).verify_bucket_region(
            bucket, audit_identity=self._audit_location_identity(None)
        )

    def _head_bucket_client(self, *, ctx: TransformContext, state_id: str, token_id: str) -> HeadBucketClient:
        if self._recorder is None or self._s3_sdk_client is None or not self._run_id:
            raise FrameworkBugError("Amazon Textract bucket verification used before on_start")
        return HeadBucketClient(
            member_token=ctx.require_member_token(),
            work_item=ctx.require_work_item(),
            execution=self._recorder,
            state_id=state_id,
            run_id=self._run_id,
            telemetry_emit=self._telemetry_emit,
            region=self._region,
            sdk_client=self._s3_sdk_client,
            token_id=token_id,
            call_mode_session=ctx.call_mode_session,
        )

    def _poll_and_collect(
        self,
        client: TextractClient,
        receipt: StartAnalysisReceipt,
        *,
        started_at: float,
        waits: LimiterWaitClock,
        replay: _SourceRow | None,
        session: CallModeSession | None,
        state_id: str,
        s3_version: str | None,
    ) -> NormalizedTextractResult | TransformResult:
        """Poll the accepted job to a terminal status and collect every result page.

        Deadline policy (AWS review 2026-11-13, finding 1):

        - ``poll_timeout`` — the job did not reach a terminal status within the
          author's ``poll_timeout_seconds`` — is a permanent row error. The
          deadline counts submission, SDK calls and polling backoff. Time
          queued for local permits is governed by the operator's cap.
        - A retryable ``GetDocumentAnalysis`` failure (throttle, 5xx,
          transport) is retried in place against the same job and the same
          page request, never by resubmitting. Only one that is still failing
          when the deadline arrives escalates to an engine row retry
          (``PluginRetryableError``); that retry resubmits with the same
          deterministic ClientRequestToken and so re-attaches to this job.

        Replay (finding 3): the source run's deadline used elapsed time,
        which replay cannot reproduce because it answers each poll at once.
        In replay the loop never sleeps, and "the deadline arrived" means "the
        source run made no further poll" (``source_has_next_poll``), so the
        replayed call sequence and outcome are the archived ones. A terminal
        page can itself return after the deadline. Its call still carries
        the semantic verdict, while the source node records ``poll_timeout``.
        Verify asks the archive the same question (``RowTimeLimit``), because its
        own speed says nothing about the source run.
        """
        limit = RowTimeLimit(
            lambda: time.monotonic() - waits.waited_seconds() - started_at,
            session=session,
            state_id=state_id,
            call_type=CallType.HTTP,
            added_later=frozenset({"bucket_region_verification"}),
        )
        deadline = self._poll_timeout_seconds
        interval = self._poll_interval_seconds
        next_token: str | None = None
        poll = TextractPoll(
            feature_types=self._feature_types,
            s3_version=s3_version,
            max_blocks=self._max_blocks,
            max_result_bytes=self._max_result_bytes,
            max_result_pages=self._max_result_pages,
        )
        transient: TextractServiceError | None = None
        while True:
            if self._shutdown_requested():
                return TransformResult.error({"reason": "shutdown_requested"}, retryable=False)
            deadline_reached = (
                not client.source_has_next_poll(job_id=receipt.job_id, next_token=next_token)
                if replay is not None
                else limit.reached(deadline)
            )
            if deadline_reached:
                if transient is not None:
                    raise self._transient_poll_escalation(transient)
                return limit.confirm(TransformResult.error({"reason": "poll_timeout"}, retryable=False))
            try:
                page = client.get_document_analysis(job_id=receipt.job_id, next_token=next_token, poll=poll)
            except TextractIdempotencyInvariantError as error:
                raise FrameworkBugError("Amazon Textract idempotency invariant failed") from error
            except TextractServiceError as error:
                if not error.retryable:
                    return TransformResult.error(
                        {"reason": "poll_failed", "error_type": "service_error", "code": error.code},
                        retryable=False,
                    )
                # The audited client recorded the failed poll. Retry the same
                # request in place after the poll backoff; the accepted job
                # keeps running, so resubmitting would only add risk.
                transient = error
                if replay is not None:
                    continue
                if limit.retryable(deadline):
                    raise self._transient_poll_escalation(error) from error
                sleep_seconds = limit.pause(interval, deadline)
                if sleep_seconds > 0 and self._wait_for_shutdown(sleep_seconds):
                    return TransformResult.error({"reason": "shutdown_requested"}, retryable=False)
                interval = min(interval * self._poll_backoff_multiplier, self._poll_max_interval_seconds)
                continue
            except TextractResponseError as error:
                poll_reason: TransformErrorCategory = "result_too_large" if error.category == "response_too_large" else "malformed_response"
                return TransformResult.error({"reason": poll_reason, "error_type": "poll_response"}, retryable=False)
            transient = None

            if self._shutdown_requested():
                return TransformResult.error({"reason": "shutdown_requested"}, retryable=False)
            verdict = page.verdict
            if replay is None:
                expired = limit.reached(deadline)
            else:
                # Only a terminal verdict would skip the next archive lookup.
                expired = replay.poll_timed_out and (verdict.row_error is not None or verdict.normalized is not None)
            if expired:
                return limit.confirm(TransformResult.error({"reason": "poll_timeout"}, retryable=False))

            if verdict.row_error is not None:
                return TransformResult.error(verdict.row_error, retryable=False)
            if verdict.normalized is not None:
                return verdict.normalized
            if page.next_token is not None:
                next_token = page.next_token
                continue
            if replay is not None:
                continue
            if limit.reached(deadline):
                return limit.confirm(TransformResult.error({"reason": "poll_timeout"}, retryable=False))
            sleep_seconds = limit.pause(interval, deadline)
            if sleep_seconds > 0 and self._wait_for_shutdown(sleep_seconds):
                return TransformResult.error({"reason": "shutdown_requested"}, retryable=False)
            interval = min(interval * self._poll_backoff_multiplier, self._poll_max_interval_seconds)

    @staticmethod
    def _transient_poll_escalation(error: TextractServiceError) -> PluginRetryableError:
        return PluginRetryableError(
            f"Amazon Textract GetDocumentAnalysis still failing (transient) at the poll deadline: {error.code}",
            retryable=True,
        )

    def _build_enriched_result(
        self,
        row: PipelineRow,
        receipt: StartAnalysisReceipt,
        normalized: NormalizedTextractResult,
    ) -> TransformResult:
        output = row.to_dict()
        if self._text_field is not None:
            output[self._text_field] = normalized.text
        if self._page_count_field is not None:
            output[self._page_count_field] = normalized.page_count
        if self._metadata_field is not None:
            output[self._metadata_field] = deep_thaw(normalized.metadata)
        if self._result_field is not None:
            output[self._result_field] = deep_thaw(normalized.native_result)
        facet_values = {
            "pages": normalized.pages,
            "tables": normalized.tables,
            "forms": normalized.forms,
            "queries": normalized.queries,
            "signatures": normalized.signatures,
            "layout": normalized.layout,
        }
        for facet_name, field_name in self._facet_fields.items():
            output[field_name] = deep_thaw(facet_values[facet_name])

        output_contract = narrow_contract_to_output(input_contract=row.contract, output_row=output)
        output_contract = self._apply_declared_output_field_contracts(output_contract)
        output_contract = self._align_output_contract(output_contract)
        metadata = normalized.metadata
        # `normalize_textract_result` always builds `warnings` as a list
        # (frozen to a tuple on the result), so its length needs no shape guard.
        warning_count = len(metadata["warnings"])
        return TransformResult.success(
            PipelineRow(output, output_contract),
            success_reason={
                "action": "enriched",
                "fields_added": sorted(self.declared_output_fields),
                "metadata": {
                    "job_id": receipt.job_id,
                    "page_count": normalized.page_count,
                    "block_count": normalized.block_count,
                    "model_version": metadata["model_version"],
                    "warning_count": warning_count,
                    "feature_types": list(self._feature_types),
                    "result_status": "succeeded",
                },
            },
        )

    def forward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        row = probe
        if self._bucket_field is not None:
            row = self._augment_invariant_probe_row(row, field_name=self._bucket_field, value="probe-bucket")
        row = self._augment_invariant_probe_row(row, field_name=self._key_field, value="probe-document.pdf")
        return [row]

    def execute_forward_invariant_probe(self, probe_rows: list[PipelineRow], ctx: Any) -> TransformResult:
        if len(probe_rows) != 1:
            raise FrameworkBugError(f"{self.__class__.__name__}.execute_forward_invariant_probe() requires exactly one row")
        if ctx.landscape is None:
            raise FrameworkBugError("Amazon Textract invariant probe requires Landscape audit recording")

        class _ProbeSDK:
            def start_document_analysis(self, **_kwargs: Any) -> Mapping[str, Any]:
                return {"JobId": "job-probe", "ResponseMetadata": {"RetryAttempts": 0}}

            def get_document_analysis(self, **_kwargs: Any) -> Mapping[str, Any]:
                return {
                    "JobStatus": "SUCCEEDED",
                    "DocumentMetadata": {"Pages": 1},
                    "AnalyzeDocumentModelVersion": "probe-model",
                    "Blocks": [
                        {"BlockType": "PAGE", "Id": "page-probe", "Page": 1},
                        {
                            "BlockType": "LINE",
                            "Id": "line-probe",
                            "Page": 1,
                            "Text": "probe",
                            "Confidence": 100.0,
                        },
                    ],
                    "ResponseMetadata": {"RetryAttempts": 0},
                }

            def close(self) -> None:
                return None

        class _ProbeS3SDK:
            def head_bucket(self, **_kwargs: Any) -> Mapping[str, Any]:
                return {
                    "BucketRegion": self_region,
                    "ResponseMetadata": {"HTTPStatusCode": 200, "RetryAttempts": 0},
                }

            def close(self) -> None:
                return None

        self_region = self._region

        prior_recorder = self._recorder
        prior_run_id = self._run_id
        prior_node_id = self._node_id
        prior_telemetry = self._telemetry_emit
        prior_sdk = self._sdk_client
        prior_s3_sdk = self._s3_sdk_client
        prior_bucket_region_coordinator = self._bucket_region_coordinator
        prior_limiter = self._limiter
        prior_clients = self._row_clients
        prior_shutdown = self._shutdown
        prior_run_shutdown = self._run_shutdown
        prior_run_mode = self._run_mode
        try:
            self._recorder = ctx.landscape
            self._run_id = ctx.run_id
            self._node_id = "textract-invariant-probe"
            self._telemetry_emit = ctx.telemetry_emit
            self._sdk_client = _ProbeSDK()
            self._s3_sdk_client = _ProbeS3SDK()
            self._bucket_region_coordinator = BucketRegionCoordinator()
            self._limiter = None
            self._row_clients = {}
            self._shutdown = threading.Event()
            self._run_shutdown = None
            self._run_mode = None
            state_id = ctx.state_id or "textract-invariant-probe-state"
            token_id = ctx.token.token_id if ctx.token is not None else "textract-invariant-probe-token"
            return self._process_single_with_state(probe_rows[0], state_id, token_id=token_id, ctx=ctx)
        finally:
            self._recorder = prior_recorder
            self._run_id = prior_run_id
            self._node_id = prior_node_id
            self._telemetry_emit = prior_telemetry
            self._sdk_client = prior_sdk
            self._s3_sdk_client = prior_s3_sdk
            self._bucket_region_coordinator = prior_bucket_region_coordinator
            self._limiter = prior_limiter
            self._row_clients = prior_clients
            self._shutdown = prior_shutdown
            self._run_shutdown = prior_run_shutdown
            self._run_mode = prior_run_mode

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is not None:
            return None
        return PluginAssistance(
            plugin_name=cls.name,
            issue_code=None,
            summary=(
                "Analyze S3-backed documents asynchronously with Amazon Textract and enrich each row only after "
                "all result pages validate. Configure AWS identity through the default chain or ELSPETH secret refs."
            ),
            composer_hints=(
                ComposerHint(
                    "Locate documents with a static bucket (plus optional key_prefix) and per-row keys in key_field, "
                    "or with per-row bucket_field and key_field; the two location modes are mutually exclusive.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "In static bucket mode rows carry relative object keys only — never bucket names or locations.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "QUERIES requires query definitions; inline document bytes belong in aws_textract_inline_analysis.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "Multipage PDFs can alternatively be split with pdf_rasterize and analyzed inline page by page.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "For explicit AWS credentials, use ELSPETH markers such as {secret_ref: AWS_ACCESS_KEY_ID}.", requires_tools=frozenset()
                ),
            ),
        )
