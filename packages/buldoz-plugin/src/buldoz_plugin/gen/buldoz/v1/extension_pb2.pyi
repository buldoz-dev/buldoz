import datetime

from google.protobuf import duration_pb2 as _duration_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Phase(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PHASE_UNSPECIFIED: _ClassVar[Phase]
    PHASE_RESOLVE: _ClassVar[Phase]
    PHASE_OBSERVE: _ClassVar[Phase]
    PHASE_SECRETS: _ClassVar[Phase]
    PHASE_APPLY: _ClassVar[Phase]
PHASE_UNSPECIFIED: Phase
PHASE_RESOLVE: Phase
PHASE_OBSERVE: Phase
PHASE_SECRETS: Phase
PHASE_APPLY: Phase

class JsonValue(_message.Message):
    __slots__ = ("json",)
    JSON_FIELD_NUMBER: _ClassVar[int]
    json: bytes
    def __init__(self, json: _Optional[bytes] = ...) -> None: ...

class AttributePath(_message.Message):
    __slots__ = ("steps",)
    class Step(_message.Message):
        __slots__ = ("attribute_name", "element_key_string", "element_key_int")
        ATTRIBUTE_NAME_FIELD_NUMBER: _ClassVar[int]
        ELEMENT_KEY_STRING_FIELD_NUMBER: _ClassVar[int]
        ELEMENT_KEY_INT_FIELD_NUMBER: _ClassVar[int]
        attribute_name: str
        element_key_string: str
        element_key_int: int
        def __init__(self, attribute_name: _Optional[str] = ..., element_key_string: _Optional[str] = ..., element_key_int: _Optional[int] = ...) -> None: ...
    STEPS_FIELD_NUMBER: _ClassVar[int]
    steps: _containers.RepeatedCompositeFieldContainer[AttributePath.Step]
    def __init__(self, steps: _Optional[_Iterable[_Union[AttributePath.Step, _Mapping]]] = ...) -> None: ...

class MarkedValue(_message.Message):
    __slots__ = ("value", "sensitive_paths")
    VALUE_FIELD_NUMBER: _ClassVar[int]
    SENSITIVE_PATHS_FIELD_NUMBER: _ClassVar[int]
    value: JsonValue
    sensitive_paths: _containers.RepeatedCompositeFieldContainer[AttributePath]
    def __init__(self, value: _Optional[_Union[JsonValue, _Mapping]] = ..., sensitive_paths: _Optional[_Iterable[_Union[AttributePath, _Mapping]]] = ...) -> None: ...

class BackendConfig(_message.Message):
    __slots__ = ("backend_id", "config")
    BACKEND_ID_FIELD_NUMBER: _ClassVar[int]
    CONFIG_FIELD_NUMBER: _ClassVar[int]
    backend_id: str
    config: JsonValue
    def __init__(self, backend_id: _Optional[str] = ..., config: _Optional[_Union[JsonValue, _Mapping]] = ...) -> None: ...

class Error(_message.Message):
    __slots__ = ("message", "path", "raw", "correlation_id", "retry_after", "refresh_credentials")
    class Class(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        CLASS_UNSPECIFIED: _ClassVar[Error.Class]
        TRANSIENT: _ClassVar[Error.Class]
        THROTTLED: _ClassVar[Error.Class]
        ALREADY_EXISTS: _ClassVar[Error.Class]
        PRECONDITION_FAILED: _ClassVar[Error.Class]
        DEPENDENCY_VIOLATION: _ClassVar[Error.Class]
        OPERATION_IN_PROGRESS: _ClassVar[Error.Class]
        NOT_FOUND: _ClassVar[Error.Class]
        INVALID: _ClassVar[Error.Class]
        FORBIDDEN: _ClassVar[Error.Class]
        QUOTA_EXCEEDED: _ClassVar[Error.Class]
        FATAL: _ClassVar[Error.Class]
    CLASS_UNSPECIFIED: Error.Class
    TRANSIENT: Error.Class
    THROTTLED: Error.Class
    ALREADY_EXISTS: Error.Class
    PRECONDITION_FAILED: Error.Class
    DEPENDENCY_VIOLATION: Error.Class
    OPERATION_IN_PROGRESS: Error.Class
    NOT_FOUND: Error.Class
    INVALID: Error.Class
    FORBIDDEN: Error.Class
    QUOTA_EXCEEDED: Error.Class
    FATAL: Error.Class
    class Raw(_message.Message):
        __slots__ = ("code", "message", "http_status", "body")
        CODE_FIELD_NUMBER: _ClassVar[int]
        MESSAGE_FIELD_NUMBER: _ClassVar[int]
        HTTP_STATUS_FIELD_NUMBER: _ClassVar[int]
        BODY_FIELD_NUMBER: _ClassVar[int]
        code: str
        message: str
        http_status: int
        body: bytes
        def __init__(self, code: _Optional[str] = ..., message: _Optional[str] = ..., http_status: _Optional[int] = ..., body: _Optional[bytes] = ...) -> None: ...
    CLASS_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    RAW_FIELD_NUMBER: _ClassVar[int]
    CORRELATION_ID_FIELD_NUMBER: _ClassVar[int]
    RETRY_AFTER_FIELD_NUMBER: _ClassVar[int]
    REFRESH_CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    message: str
    path: AttributePath
    raw: Error.Raw
    correlation_id: str
    retry_after: _duration_pb2.Duration
    refresh_credentials: bool
    def __init__(self, message: _Optional[str] = ..., path: _Optional[_Union[AttributePath, _Mapping]] = ..., raw: _Optional[_Union[Error.Raw, _Mapping]] = ..., correlation_id: _Optional[str] = ..., retry_after: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ..., refresh_credentials: _Optional[bool] = ..., **kwargs) -> None: ...

class DescribeRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class DescribeResponse(_message.Message):
    __slots__ = ("kind", "contract", "config_schema", "identity_config", "types", "capabilities", "ownership_codec", "pid_format", "concurrency")
    class TypesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: TypeInfo
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[TypeInfo, _Mapping]] = ...) -> None: ...
    KIND_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_FIELD_NUMBER: _ClassVar[int]
    CONFIG_SCHEMA_FIELD_NUMBER: _ClassVar[int]
    IDENTITY_CONFIG_FIELD_NUMBER: _ClassVar[int]
    TYPES_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    OWNERSHIP_CODEC_FIELD_NUMBER: _ClassVar[int]
    PID_FORMAT_FIELD_NUMBER: _ClassVar[int]
    CONCURRENCY_FIELD_NUMBER: _ClassVar[int]
    kind: str
    contract: int
    config_schema: JsonValue
    identity_config: _containers.RepeatedScalarFieldContainer[str]
    types: _containers.MessageMap[str, TypeInfo]
    capabilities: Capabilities
    ownership_codec: OwnershipCodec
    pid_format: str
    concurrency: Concurrency
    def __init__(self, kind: _Optional[str] = ..., contract: _Optional[int] = ..., config_schema: _Optional[_Union[JsonValue, _Mapping]] = ..., identity_config: _Optional[_Iterable[str]] = ..., types: _Optional[_Mapping[str, TypeInfo]] = ..., capabilities: _Optional[_Union[Capabilities, _Mapping]] = ..., ownership_codec: _Optional[_Union[OwnershipCodec, _Mapping]] = ..., pid_format: _Optional[str] = ..., concurrency: _Optional[_Union[Concurrency, _Mapping]] = ...) -> None: ...

class TypeInfo(_message.Message):
    __slots__ = ("registry_entry_hash",)
    REGISTRY_ENTRY_HASH_FIELD_NUMBER: _ClassVar[int]
    registry_entry_hash: str
    def __init__(self, registry_entry_hash: _Optional[str] = ...) -> None: ...

class Capabilities(_message.Message):
    __slots__ = ("events", "lro", "unowned_since", "put_secret", "sink_schemes", "kek_schemes", "owned_types")
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    LRO_FIELD_NUMBER: _ClassVar[int]
    UNOWNED_SINCE_FIELD_NUMBER: _ClassVar[int]
    PUT_SECRET_FIELD_NUMBER: _ClassVar[int]
    SINK_SCHEMES_FIELD_NUMBER: _ClassVar[int]
    KEK_SCHEMES_FIELD_NUMBER: _ClassVar[int]
    OWNED_TYPES_FIELD_NUMBER: _ClassVar[int]
    events: bool
    lro: bool
    unowned_since: bool
    put_secret: bool
    sink_schemes: _containers.RepeatedScalarFieldContainer[str]
    kek_schemes: _containers.RepeatedScalarFieldContainer[str]
    owned_types: bool
    def __init__(self, events: _Optional[bool] = ..., lro: _Optional[bool] = ..., unowned_since: _Optional[bool] = ..., put_secret: _Optional[bool] = ..., sink_schemes: _Optional[_Iterable[str]] = ..., kek_schemes: _Optional[_Iterable[str]] = ..., owned_types: _Optional[bool] = ...) -> None: ...

class OwnershipCodec(_message.Message):
    __slots__ = ("keys", "value_charset", "value_max", "case_sensitive")
    class Keys(_message.Message):
        __slots__ = ("managed_by", "stack", "address")
        MANAGED_BY_FIELD_NUMBER: _ClassVar[int]
        STACK_FIELD_NUMBER: _ClassVar[int]
        ADDRESS_FIELD_NUMBER: _ClassVar[int]
        managed_by: str
        stack: str
        address: str
        def __init__(self, managed_by: _Optional[str] = ..., stack: _Optional[str] = ..., address: _Optional[str] = ...) -> None: ...
    KEYS_FIELD_NUMBER: _ClassVar[int]
    VALUE_CHARSET_FIELD_NUMBER: _ClassVar[int]
    VALUE_MAX_FIELD_NUMBER: _ClassVar[int]
    CASE_SENSITIVE_FIELD_NUMBER: _ClassVar[int]
    keys: OwnershipCodec.Keys
    value_charset: str
    value_max: int
    case_sensitive: bool
    def __init__(self, keys: _Optional[_Union[OwnershipCodec.Keys, _Mapping]] = ..., value_charset: _Optional[str] = ..., value_max: _Optional[int] = ..., case_sensitive: _Optional[bool] = ...) -> None: ...

class Concurrency(_message.Message):
    __slots__ = ("max_inflight", "rates_per_second", "op_family")
    class RatesPerSecondEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...
    class OpFamilyEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: OpFamilies
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[OpFamilies, _Mapping]] = ...) -> None: ...
    MAX_INFLIGHT_FIELD_NUMBER: _ClassVar[int]
    RATES_PER_SECOND_FIELD_NUMBER: _ClassVar[int]
    OP_FAMILY_FIELD_NUMBER: _ClassVar[int]
    max_inflight: int
    rates_per_second: _containers.ScalarMap[str, float]
    op_family: _containers.MessageMap[str, OpFamilies]
    def __init__(self, max_inflight: _Optional[int] = ..., rates_per_second: _Optional[_Mapping[str, float]] = ..., op_family: _Optional[_Mapping[str, OpFamilies]] = ...) -> None: ...

class OpFamilies(_message.Message):
    __slots__ = ("by_op",)
    class ByOpEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    BY_OP_FIELD_NUMBER: _ClassVar[int]
    by_op: _containers.ScalarMap[str, str]
    def __init__(self, by_op: _Optional[_Mapping[str, str]] = ...) -> None: ...

class WhoAmIRequest(_message.Message):
    __slots__ = ("phase", "backend")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ...) -> None: ...

class WhoAmIResponse(_message.Message):
    __slots__ = ("principal", "identity", "error", "ownership_codec")
    class IdentityEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PRINCIPAL_FIELD_NUMBER: _ClassVar[int]
    IDENTITY_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    OWNERSHIP_CODEC_FIELD_NUMBER: _ClassVar[int]
    principal: str
    identity: _containers.ScalarMap[str, str]
    error: Error
    ownership_codec: OwnershipCodec
    def __init__(self, principal: _Optional[str] = ..., identity: _Optional[_Mapping[str, str]] = ..., error: _Optional[_Union[Error, _Mapping]] = ..., ownership_codec: _Optional[_Union[OwnershipCodec, _Mapping]] = ...) -> None: ...

class UpdateCredentialsRequest(_message.Message):
    __slots__ = ("phase", "backend", "credentials", "expires_at")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    EXPIRES_AT_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    credentials: JsonValue
    expires_at: _timestamp_pb2.Timestamp
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., credentials: _Optional[_Union[JsonValue, _Mapping]] = ..., expires_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class UpdateCredentialsResponse(_message.Message):
    __slots__ = ("error",)
    ERROR_FIELD_NUMBER: _ClassVar[int]
    error: Error
    def __init__(self, error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class ObserveBatchRequest(_message.Message):
    __slots__ = ("phase", "backend", "requests")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    REQUESTS_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    requests: _containers.RepeatedCompositeFieldContainer[ObserveRequest]
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., requests: _Optional[_Iterable[_Union[ObserveRequest, _Mapping]]] = ...) -> None: ...

class ObserveRequest(_message.Message):
    __slots__ = ("request_id", "type", "by_ids", "by_owner", "children_of", "by_natural_key", "unowned_since", "inventory")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    BY_IDS_FIELD_NUMBER: _ClassVar[int]
    BY_OWNER_FIELD_NUMBER: _ClassVar[int]
    CHILDREN_OF_FIELD_NUMBER: _ClassVar[int]
    BY_NATURAL_KEY_FIELD_NUMBER: _ClassVar[int]
    UNOWNED_SINCE_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    request_id: int
    type: str
    by_ids: ByIds
    by_owner: ByOwner
    children_of: ChildrenOf
    by_natural_key: ByNaturalKey
    unowned_since: UnownedSince
    inventory: Inventory
    def __init__(self, request_id: _Optional[int] = ..., type: _Optional[str] = ..., by_ids: _Optional[_Union[ByIds, _Mapping]] = ..., by_owner: _Optional[_Union[ByOwner, _Mapping]] = ..., children_of: _Optional[_Union[ChildrenOf, _Mapping]] = ..., by_natural_key: _Optional[_Union[ByNaturalKey, _Mapping]] = ..., unowned_since: _Optional[_Union[UnownedSince, _Mapping]] = ..., inventory: _Optional[_Union[Inventory, _Mapping]] = ...) -> None: ...

class ByIds(_message.Message):
    __slots__ = ("identifiers",)
    IDENTIFIERS_FIELD_NUMBER: _ClassVar[int]
    identifiers: _containers.RepeatedCompositeFieldContainer[JsonValue]
    def __init__(self, identifiers: _Optional[_Iterable[_Union[JsonValue, _Mapping]]] = ...) -> None: ...

class ByOwner(_message.Message):
    __slots__ = ("encoded_store_id", "encoded_stack")
    ENCODED_STORE_ID_FIELD_NUMBER: _ClassVar[int]
    ENCODED_STACK_FIELD_NUMBER: _ClassVar[int]
    encoded_store_id: str
    encoded_stack: str
    def __init__(self, encoded_store_id: _Optional[str] = ..., encoded_stack: _Optional[str] = ...) -> None: ...

class ChildrenOf(_message.Message):
    __slots__ = ("parent_pid", "collection")
    PARENT_PID_FIELD_NUMBER: _ClassVar[int]
    COLLECTION_FIELD_NUMBER: _ClassVar[int]
    parent_pid: str
    collection: str
    def __init__(self, parent_pid: _Optional[str] = ..., collection: _Optional[str] = ...) -> None: ...

class ByNaturalKey(_message.Message):
    __slots__ = ("keys",)
    KEYS_FIELD_NUMBER: _ClassVar[int]
    keys: _containers.RepeatedCompositeFieldContainer[JsonValue]
    def __init__(self, keys: _Optional[_Iterable[_Union[JsonValue, _Mapping]]] = ...) -> None: ...

class UnownedSince(_message.Message):
    __slots__ = ("since",)
    SINCE_FIELD_NUMBER: _ClassVar[int]
    since: _timestamp_pb2.Timestamp
    def __init__(self, since: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class Inventory(_message.Message):
    __slots__ = ("filter",)
    FILTER_FIELD_NUMBER: _ClassVar[int]
    filter: JsonValue
    def __init__(self, filter: _Optional[_Union[JsonValue, _Mapping]] = ...) -> None: ...

class ObserveBatchResponse(_message.Message):
    __slots__ = ("request_id", "observation", "absent", "partial", "done")
    class Absent(_message.Message):
        __slots__ = ("identifier",)
        IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
        identifier: JsonValue
        def __init__(self, identifier: _Optional[_Union[JsonValue, _Mapping]] = ...) -> None: ...
    class Partial(_message.Message):
        __slots__ = ("error",)
        ERROR_FIELD_NUMBER: _ClassVar[int]
        error: Error
        def __init__(self, error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...
    class Done(_message.Message):
        __slots__ = ()
        def __init__(self) -> None: ...
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    OBSERVATION_FIELD_NUMBER: _ClassVar[int]
    ABSENT_FIELD_NUMBER: _ClassVar[int]
    PARTIAL_FIELD_NUMBER: _ClassVar[int]
    DONE_FIELD_NUMBER: _ClassVar[int]
    request_id: int
    observation: Observation
    absent: ObserveBatchResponse.Absent
    partial: ObserveBatchResponse.Partial
    done: ObserveBatchResponse.Done
    def __init__(self, request_id: _Optional[int] = ..., observation: _Optional[_Union[Observation, _Mapping]] = ..., absent: _Optional[_Union[ObserveBatchResponse.Absent, _Mapping]] = ..., partial: _Optional[_Union[ObserveBatchResponse.Partial, _Mapping]] = ..., done: _Optional[_Union[ObserveBatchResponse.Done, _Mapping]] = ...) -> None: ...

class Observation(_message.Message):
    __slots__ = ("pid", "identifier", "type", "properties", "tags", "etag", "observed_at", "via", "created_at")
    class Via(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        VIA_UNSPECIFIED: _ClassVar[Observation.Via]
        BULK: _ClassVar[Observation.Via]
        READ: _ClassVar[Observation.Via]
    VIA_UNSPECIFIED: Observation.Via
    BULK: Observation.Via
    READ: Observation.Via
    class TagsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PID_FIELD_NUMBER: _ClassVar[int]
    IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    PROPERTIES_FIELD_NUMBER: _ClassVar[int]
    TAGS_FIELD_NUMBER: _ClassVar[int]
    ETAG_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_AT_FIELD_NUMBER: _ClassVar[int]
    VIA_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    pid: str
    identifier: JsonValue
    type: str
    properties: MarkedValue
    tags: _containers.ScalarMap[str, str]
    etag: str
    observed_at: _timestamp_pb2.Timestamp
    via: Observation.Via
    created_at: _timestamp_pb2.Timestamp
    def __init__(self, pid: _Optional[str] = ..., identifier: _Optional[_Union[JsonValue, _Mapping]] = ..., type: _Optional[str] = ..., properties: _Optional[_Union[MarkedValue, _Mapping]] = ..., tags: _Optional[_Mapping[str, str]] = ..., etag: _Optional[str] = ..., observed_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., via: _Optional[_Union[Observation.Via, str]] = ..., created_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class IdentifyRequest(_message.Message):
    __slots__ = ("phase", "backend", "type", "mode", "desired", "client_token", "ownership_tags", "pid_expected", "identifier_hint", "exclude_pids", "window_from", "window_to")
    class Mode(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        MODE_UNSPECIFIED: _ClassVar[IdentifyRequest.Mode]
        PLAN: _ClassVar[IdentifyRequest.Mode]
        RECOVER: _ClassVar[IdentifyRequest.Mode]
    MODE_UNSPECIFIED: IdentifyRequest.Mode
    PLAN: IdentifyRequest.Mode
    RECOVER: IdentifyRequest.Mode
    class OwnershipTagsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    MODE_FIELD_NUMBER: _ClassVar[int]
    DESIRED_FIELD_NUMBER: _ClassVar[int]
    CLIENT_TOKEN_FIELD_NUMBER: _ClassVar[int]
    OWNERSHIP_TAGS_FIELD_NUMBER: _ClassVar[int]
    PID_EXPECTED_FIELD_NUMBER: _ClassVar[int]
    IDENTIFIER_HINT_FIELD_NUMBER: _ClassVar[int]
    EXCLUDE_PIDS_FIELD_NUMBER: _ClassVar[int]
    WINDOW_FROM_FIELD_NUMBER: _ClassVar[int]
    WINDOW_TO_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    type: str
    mode: IdentifyRequest.Mode
    desired: JsonValue
    client_token: str
    ownership_tags: _containers.ScalarMap[str, str]
    pid_expected: str
    identifier_hint: JsonValue
    exclude_pids: _containers.RepeatedScalarFieldContainer[str]
    window_from: _timestamp_pb2.Timestamp
    window_to: _timestamp_pb2.Timestamp
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., type: _Optional[str] = ..., mode: _Optional[_Union[IdentifyRequest.Mode, str]] = ..., desired: _Optional[_Union[JsonValue, _Mapping]] = ..., client_token: _Optional[str] = ..., ownership_tags: _Optional[_Mapping[str, str]] = ..., pid_expected: _Optional[str] = ..., identifier_hint: _Optional[_Union[JsonValue, _Mapping]] = ..., exclude_pids: _Optional[_Iterable[str]] = ..., window_from: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., window_to: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class IdentifyResponse(_message.Message):
    __slots__ = ("found", "not_found", "ambiguous", "unknown_until_create", "error")
    class Found(_message.Message):
        __slots__ = ("pid", "identifier")
        PID_FIELD_NUMBER: _ClassVar[int]
        IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
        pid: str
        identifier: JsonValue
        def __init__(self, pid: _Optional[str] = ..., identifier: _Optional[_Union[JsonValue, _Mapping]] = ...) -> None: ...
    class NotFound(_message.Message):
        __slots__ = ()
        def __init__(self) -> None: ...
    class Ambiguous(_message.Message):
        __slots__ = ("candidates",)
        CANDIDATES_FIELD_NUMBER: _ClassVar[int]
        candidates: _containers.RepeatedCompositeFieldContainer[IdentifyResponse.Found]
        def __init__(self, candidates: _Optional[_Iterable[_Union[IdentifyResponse.Found, _Mapping]]] = ...) -> None: ...
    class UnknownUntilCreate(_message.Message):
        __slots__ = ()
        def __init__(self) -> None: ...
    FOUND_FIELD_NUMBER: _ClassVar[int]
    NOT_FOUND_FIELD_NUMBER: _ClassVar[int]
    AMBIGUOUS_FIELD_NUMBER: _ClassVar[int]
    UNKNOWN_UNTIL_CREATE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    found: IdentifyResponse.Found
    not_found: IdentifyResponse.NotFound
    ambiguous: IdentifyResponse.Ambiguous
    unknown_until_create: IdentifyResponse.UnknownUntilCreate
    error: Error
    def __init__(self, found: _Optional[_Union[IdentifyResponse.Found, _Mapping]] = ..., not_found: _Optional[_Union[IdentifyResponse.NotFound, _Mapping]] = ..., ambiguous: _Optional[_Union[IdentifyResponse.Ambiguous, _Mapping]] = ..., unknown_until_create: _Optional[_Union[IdentifyResponse.UnknownUntilCreate, _Mapping]] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class ApplyRequest(_message.Message):
    __slots__ = ("phase", "backend", "op", "step", "type", "identifier", "desired", "prior", "ownership_tags", "client_token", "deadline")
    class Op(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        OP_UNSPECIFIED: _ClassVar[ApplyRequest.Op]
        CREATE: _ClassVar[ApplyRequest.Op]
        UPDATE: _ClassVar[ApplyRequest.Op]
        DELETE: _ClassVar[ApplyRequest.Op]
    OP_UNSPECIFIED: ApplyRequest.Op
    CREATE: ApplyRequest.Op
    UPDATE: ApplyRequest.Op
    DELETE: ApplyRequest.Op
    class OwnershipTagsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    OP_FIELD_NUMBER: _ClassVar[int]
    STEP_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
    DESIRED_FIELD_NUMBER: _ClassVar[int]
    PRIOR_FIELD_NUMBER: _ClassVar[int]
    OWNERSHIP_TAGS_FIELD_NUMBER: _ClassVar[int]
    CLIENT_TOKEN_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    op: ApplyRequest.Op
    step: str
    type: str
    identifier: JsonValue
    desired: JsonValue
    prior: Prior
    ownership_tags: _containers.ScalarMap[str, str]
    client_token: str
    deadline: _timestamp_pb2.Timestamp
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., op: _Optional[_Union[ApplyRequest.Op, str]] = ..., step: _Optional[str] = ..., type: _Optional[str] = ..., identifier: _Optional[_Union[JsonValue, _Mapping]] = ..., desired: _Optional[_Union[JsonValue, _Mapping]] = ..., prior: _Optional[_Union[Prior, _Mapping]] = ..., ownership_tags: _Optional[_Mapping[str, str]] = ..., client_token: _Optional[str] = ..., deadline: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class Prior(_message.Message):
    __slots__ = ("applied", "observed", "private", "etag")
    APPLIED_FIELD_NUMBER: _ClassVar[int]
    OBSERVED_FIELD_NUMBER: _ClassVar[int]
    PRIVATE_FIELD_NUMBER: _ClassVar[int]
    ETAG_FIELD_NUMBER: _ClassVar[int]
    applied: JsonValue
    observed: JsonValue
    private: bytes
    etag: str
    def __init__(self, applied: _Optional[_Union[JsonValue, _Mapping]] = ..., observed: _Optional[_Union[JsonValue, _Mapping]] = ..., private: _Optional[bytes] = ..., etag: _Optional[str] = ...) -> None: ...

class PollRequest(_message.Message):
    __slots__ = ("phase", "backend", "type", "lro_token", "deadline")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    LRO_TOKEN_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    type: str
    lro_token: str
    deadline: _timestamp_pb2.Timestamp
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., type: _Optional[str] = ..., lro_token: _Optional[str] = ..., deadline: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class OperationResult(_message.Message):
    __slots__ = ("done", "pending", "error")
    class Done(_message.Message):
        __slots__ = ("pid", "identifier", "properties", "private", "etag")
        PID_FIELD_NUMBER: _ClassVar[int]
        IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
        PROPERTIES_FIELD_NUMBER: _ClassVar[int]
        PRIVATE_FIELD_NUMBER: _ClassVar[int]
        ETAG_FIELD_NUMBER: _ClassVar[int]
        pid: str
        identifier: JsonValue
        properties: MarkedValue
        private: bytes
        etag: str
        def __init__(self, pid: _Optional[str] = ..., identifier: _Optional[_Union[JsonValue, _Mapping]] = ..., properties: _Optional[_Union[MarkedValue, _Mapping]] = ..., private: _Optional[bytes] = ..., etag: _Optional[str] = ...) -> None: ...
    class Pending(_message.Message):
        __slots__ = ("lro_token", "identifier", "retry_after")
        LRO_TOKEN_FIELD_NUMBER: _ClassVar[int]
        IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
        RETRY_AFTER_FIELD_NUMBER: _ClassVar[int]
        lro_token: str
        identifier: JsonValue
        retry_after: _duration_pb2.Duration
        def __init__(self, lro_token: _Optional[str] = ..., identifier: _Optional[_Union[JsonValue, _Mapping]] = ..., retry_after: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ...) -> None: ...
    DONE_FIELD_NUMBER: _ClassVar[int]
    PENDING_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    done: OperationResult.Done
    pending: OperationResult.Pending
    error: Error
    def __init__(self, done: _Optional[_Union[OperationResult.Done, _Mapping]] = ..., pending: _Optional[_Union[OperationResult.Pending, _Mapping]] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class ImportRequest(_message.Message):
    __slots__ = ("phase", "backend", "type", "identifier")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    IDENTIFIER_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    type: str
    identifier: JsonValue
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., type: _Optional[str] = ..., identifier: _Optional[_Union[JsonValue, _Mapping]] = ...) -> None: ...

class ImportResponse(_message.Message):
    __slots__ = ("observation", "private", "error")
    OBSERVATION_FIELD_NUMBER: _ClassVar[int]
    PRIVATE_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    observation: Observation
    private: bytes
    error: Error
    def __init__(self, observation: _Optional[_Union[Observation, _Mapping]] = ..., private: _Optional[bytes] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class EventsRequest(_message.Message):
    __slots__ = ("phase", "backend", "cursor", "types", "max_events")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    TYPES_FIELD_NUMBER: _ClassVar[int]
    MAX_EVENTS_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    cursor: str
    types: _containers.RepeatedScalarFieldContainer[str]
    max_events: int
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., cursor: _Optional[str] = ..., types: _Optional[_Iterable[str]] = ..., max_events: _Optional[int] = ...) -> None: ...

class EventsResponse(_message.Message):
    __slots__ = ("events", "cursor", "cursor_expired", "error")
    EVENTS_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    CURSOR_EXPIRED_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    events: _containers.RepeatedCompositeFieldContainer[Event]
    cursor: str
    cursor_expired: bool
    error: Error
    def __init__(self, events: _Optional[_Iterable[_Union[Event, _Mapping]]] = ..., cursor: _Optional[str] = ..., cursor_expired: _Optional[bool] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class Event(_message.Message):
    __slots__ = ("pid", "kind", "at")
    class Kind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        KIND_UNSPECIFIED: _ClassVar[Event.Kind]
        CHANGED: _ClassVar[Event.Kind]
        DELETED: _ClassVar[Event.Kind]
    KIND_UNSPECIFIED: Event.Kind
    CHANGED: Event.Kind
    DELETED: Event.Kind
    PID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    AT_FIELD_NUMBER: _ClassVar[int]
    pid: str
    kind: Event.Kind
    at: _timestamp_pb2.Timestamp
    def __init__(self, pid: _Optional[str] = ..., kind: _Optional[_Union[Event.Kind, str]] = ..., at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class PutSecretRequest(_message.Message):
    __slots__ = ("phase", "backend", "uri", "value", "pid", "generation", "ownership_tags")
    class OwnershipTagsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    URI_FIELD_NUMBER: _ClassVar[int]
    VALUE_FIELD_NUMBER: _ClassVar[int]
    PID_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    OWNERSHIP_TAGS_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    uri: str
    value: bytes
    pid: str
    generation: int
    ownership_tags: _containers.ScalarMap[str, str]
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., uri: _Optional[str] = ..., value: _Optional[bytes] = ..., pid: _Optional[str] = ..., generation: _Optional[int] = ..., ownership_tags: _Optional[_Mapping[str, str]] = ...) -> None: ...

class PutSecretResponse(_message.Message):
    __slots__ = ("version", "error")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    version: str
    error: Error
    def __init__(self, version: _Optional[str] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class SecretMetaRequest(_message.Message):
    __slots__ = ("phase", "backend", "uri")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    URI_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    uri: str
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., uri: _Optional[str] = ...) -> None: ...

class SecretMetaResponse(_message.Message):
    __slots__ = ("exists", "pid", "generation", "version", "error")
    EXISTS_FIELD_NUMBER: _ClassVar[int]
    PID_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    exists: bool
    pid: str
    generation: int
    version: str
    error: Error
    def __init__(self, exists: _Optional[bool] = ..., pid: _Optional[str] = ..., generation: _Optional[int] = ..., version: _Optional[str] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class GetSecretRequest(_message.Message):
    __slots__ = ("phase", "backend", "uri")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    URI_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    uri: str
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., uri: _Optional[str] = ...) -> None: ...

class GetSecretResponse(_message.Message):
    __slots__ = ("value", "version", "error")
    VALUE_FIELD_NUMBER: _ClassVar[int]
    VERSION_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    value: bytes
    version: str
    error: Error
    def __init__(self, value: _Optional[bytes] = ..., version: _Optional[str] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class WrapKeyRequest(_message.Message):
    __slots__ = ("phase", "backend", "key_uri", "plaintext", "context")
    class ContextEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    KEY_URI_FIELD_NUMBER: _ClassVar[int]
    PLAINTEXT_FIELD_NUMBER: _ClassVar[int]
    CONTEXT_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    key_uri: str
    plaintext: bytes
    context: _containers.ScalarMap[str, str]
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., key_uri: _Optional[str] = ..., plaintext: _Optional[bytes] = ..., context: _Optional[_Mapping[str, str]] = ...) -> None: ...

class WrapKeyResponse(_message.Message):
    __slots__ = ("wrapped", "error")
    WRAPPED_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    wrapped: bytes
    error: Error
    def __init__(self, wrapped: _Optional[bytes] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class UnwrapKeyRequest(_message.Message):
    __slots__ = ("phase", "backend", "key_uri", "wrapped", "context")
    class ContextEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    KEY_URI_FIELD_NUMBER: _ClassVar[int]
    WRAPPED_FIELD_NUMBER: _ClassVar[int]
    CONTEXT_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    key_uri: str
    wrapped: bytes
    context: _containers.ScalarMap[str, str]
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., key_uri: _Optional[str] = ..., wrapped: _Optional[bytes] = ..., context: _Optional[_Mapping[str, str]] = ...) -> None: ...

class UnwrapKeyResponse(_message.Message):
    __slots__ = ("plaintext", "error")
    PLAINTEXT_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    plaintext: bytes
    error: Error
    def __init__(self, plaintext: _Optional[bytes] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...

class OwnedTypesRequest(_message.Message):
    __slots__ = ("phase", "backend", "encoded_store_id", "encoded_stack")
    PHASE_FIELD_NUMBER: _ClassVar[int]
    BACKEND_FIELD_NUMBER: _ClassVar[int]
    ENCODED_STORE_ID_FIELD_NUMBER: _ClassVar[int]
    ENCODED_STACK_FIELD_NUMBER: _ClassVar[int]
    phase: Phase
    backend: BackendConfig
    encoded_store_id: str
    encoded_stack: str
    def __init__(self, phase: _Optional[_Union[Phase, str]] = ..., backend: _Optional[_Union[BackendConfig, _Mapping]] = ..., encoded_store_id: _Optional[str] = ..., encoded_stack: _Optional[str] = ...) -> None: ...

class OwnedTypesResponse(_message.Message):
    __slots__ = ("types", "complete_for", "error")
    TYPES_FIELD_NUMBER: _ClassVar[int]
    COMPLETE_FOR_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    types: _containers.RepeatedScalarFieldContainer[str]
    complete_for: _containers.RepeatedScalarFieldContainer[str]
    error: Error
    def __init__(self, types: _Optional[_Iterable[str]] = ..., complete_for: _Optional[_Iterable[str]] = ..., error: _Optional[_Union[Error, _Mapping]] = ...) -> None: ...
