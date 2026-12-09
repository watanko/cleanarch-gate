from dataclasses import dataclass
from enum import StrEnum


class Layer(StrEnum):
    DOMAIN = "domain"
    APPLICATION = "application"
    ADAPTERS = "adapters"
    INFRASTRUCTURE = "infrastructure"
    BOOTSTRAP = "bootstrap"


class Role(StrEnum):
    DOMAIN = "domain"
    DTO = "application.dto"
    PORT = "application.ports"
    USE_CASE = "application"
    ADAPTER = "adapters"
    INFRASTRUCTURE = "infrastructure"
    BOOTSTRAP = "bootstrap"


LAYERS = tuple(Layer)
CORE_LAYERS = frozenset({Layer.DOMAIN, Layer.APPLICATION})
STRICT_DEPENDENCIES = {
    Layer.DOMAIN: frozenset({Layer.DOMAIN}),
    Layer.APPLICATION: frozenset({Layer.APPLICATION, Layer.DOMAIN}),
    Layer.ADAPTERS: frozenset({Layer.ADAPTERS, Layer.APPLICATION}),
    Layer.INFRASTRUCTURE: frozenset(
        {Layer.INFRASTRUCTURE, Layer.APPLICATION, Layer.DOMAIN}
    ),
    Layer.BOOTSTRAP: frozenset(LAYERS),
}
ROLE_DEPENDENCIES = {
    Role.DOMAIN: frozenset({Role.DOMAIN}),
    Role.DTO: frozenset({Role.DTO}),
    Role.PORT: frozenset({Role.DOMAIN, Role.DTO, Role.PORT}),
    Role.USE_CASE: frozenset({Role.DOMAIN, Role.DTO, Role.PORT, Role.USE_CASE}),
    Role.ADAPTER: frozenset({Role.DTO, Role.USE_CASE, Role.ADAPTER}),
    Role.INFRASTRUCTURE: frozenset(
        {Role.DOMAIN, Role.DTO, Role.PORT, Role.INFRASTRUCTURE}
    ),
    Role.BOOTSTRAP: frozenset(
        {
            Role.DTO,
            Role.PORT,
            Role.USE_CASE,
            Role.ADAPTER,
            Role.INFRASTRUCTURE,
            Role.BOOTSTRAP,
        }
    ),
}
STRICT_DOMAIN_IMPORTS = {
    "__future__": frozenset({"annotations"}),
    "dataclasses": frozenset({"dataclass"}),
    "enum": frozenset({"StrEnum"}),
    "typing": frozenset({"Literal", "Self", "final"}),
}
FORMAL_API = "cleanarch_spec.domain.formal"
FORMAL_MARKERS = frozenset(
    {
        "machine",
        "initial",
        "transition",
        "invariant",
        "terminal",
        "progress",
        "cover",
        "predicate",
        "leads_to",
    }
)
PROOF_API = "cleanarch_spec.domain.proof"
PROOF_MARKERS = frozenset(
    {"contract", "decision_table", "law", "equivalent", "fold_contract"}
)
STRICT_APPLICATION_IMPORTS = {
    **STRICT_DOMAIN_IMPORTS,
    "collections.abc": frozenset(
        {
            "Awaitable",
            "Callable",
            "Collection",
            "Iterable",
            "Iterator",
            "Mapping",
            "Sequence",
        }
    ),
    "dataclasses": frozenset({"dataclass", "replace"}),
    "decimal": frozenset({"Decimal", "ROUND_HALF_EVEN", "ROUND_HALF_UP"}),
    "functools": frozenset({"reduce"}),
    "typing": frozenset(
        {
            "Final",
            "Literal",
            "Never",
            "Protocol",
            "Self",
            "TypeAlias",
            "TypeGuard",
            "final",
            "overload",
        }
    ),
}
STRICT_BOUNDARY_IMPORTS = {
    "__future__": frozenset({"annotations"}),
    "dataclasses": frozenset({"dataclass", "replace"}),
    "collections.abc": STRICT_APPLICATION_IMPORTS["collections.abc"],
    "typing": STRICT_APPLICATION_IMPORTS["typing"],
}
STRICT_STDLIB_IMPORTS = {
    Role.DOMAIN: STRICT_DOMAIN_IMPORTS,
    Role.DTO: STRICT_DOMAIN_IMPORTS,
    Role.PORT: STRICT_APPLICATION_IMPORTS,
    Role.USE_CASE: STRICT_APPLICATION_IMPORTS,
    Role.ADAPTER: {
        **STRICT_BOUNDARY_IMPORTS,
        "argparse": frozenset({"ArgumentParser", "Namespace"}),
        "json": frozenset({"loads", "dumps", "JSONDecodeError"}),
        "pathlib": frozenset({"PurePath", "PurePosixPath", "PureWindowsPath"}),
        "re": frozenset({"fullmatch", "Match", "Pattern"}),
    },
    Role.INFRASTRUCTURE: STRICT_BOUNDARY_IMPORTS,
    Role.BOOTSTRAP: STRICT_BOUNDARY_IMPORTS,
}
INFRASTRUCTURE_STDLIB_ROOTS = frozenset(
    {
        "asyncio",
        "bz2",
        "concurrent",
        "contextlib",
        "csv",
        "datetime",
        "email",
        "fcntl",
        "gzip",
        "hashlib",
        "hmac",
        "http",
        "io",
        "ipaddress",
        "json",
        "logging",
        "lzma",
        "multiprocessing",
        "os",
        "pathlib",
        "platform",
        "queue",
        "random",
        "secrets",
        "selectors",
        "shlex",
        "shutil",
        "signal",
        "socket",
        "sqlite3",
        "ssl",
        "stat",
        "subprocess",
        "tarfile",
        "tempfile",
        "threading",
        "time",
        "tomllib",
        "urllib",
        "uuid",
        "xml",
        "zipfile",
    }
)
CORE_STDLIB = frozenset(
    {
        "__future__",
        "abc",
        "bisect",
        "calendar",
        "collections",
        "copy",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "graphlib",
        "heapq",
        "itertools",
        "math",
        "numbers",
        "operator",
        "re",
        "statistics",
        "string",
        "types",
        "typing",
        "unicodedata",
        "uuid",
    }
)


@dataclass(frozen=True, slots=True)
class Policy:
    package: str
    domain_external: frozenset[str] = frozenset()
    application_external: frozenset[str] = frozenset()
    strict: bool = False

    def layer_of(self, module: str) -> Layer | None:
        root, _, rest = module.partition(".")
        first, _, _ = rest.partition(".")
        if root == self.package and first in LAYERS:
            return Layer(first)
        return None

    def contains(self, module: str) -> bool:
        return module.partition(".")[0] == self.package

    def role_of(self, module: str) -> Role | None:
        layer = self.layer_of(module)
        if layer == Layer.APPLICATION:
            name = module.split(".", 2)[-1].partition(".")[0]
            if name == "dto":
                return Role.DTO
            if name == "ports":
                return Role.PORT
        return Role(layer.value) if layer is not None else None

    def permits_external_symbol(
        self,
        source: str,
        module: str,
        symbol: str,
        *,
        is_stdlib: bool,
    ) -> bool:
        role = self.role_of(source)
        if role is None:
            return False
        if role == Role.DOMAIN and module == FORMAL_API:
            return symbol in FORMAL_MARKERS
        if role == Role.DOMAIN and module == PROOF_API:
            return symbol in PROOF_MARKERS
        if is_stdlib and symbol in STRICT_STDLIB_IMPORTS[role].get(module, ()):
            return True
        if role != Role.INFRASTRUCTURE:
            return False

        public = all(not part.startswith("_") for part in (*module.split("."), symbol))
        root = module.partition(".")[0]
        return public and (not is_stdlib or root in INFRASTRUCTURE_STDLIB_ROOTS)

    def allows_layer(self, origin: Layer, target: Layer) -> bool:
        if self.strict:
            return target in STRICT_DEPENDENCIES[origin]
        return LAYERS.index(target) <= LAYERS.index(origin)

    def allows_external(self, origin: Layer, module: str) -> bool:
        root = module.partition(".")[0]
        return (
            origin not in CORE_LAYERS
            or root in CORE_STDLIB
            or root in self.domain_external
            or (origin == Layer.APPLICATION and root in self.application_external)
        )
