"""The generator frontier-memory finds through its hosted_generators entry point group."""
from frontier_memory.hosted import HostedGenerator

GENERATOR = HostedGenerator(harness="lobu", backend="lobu", runner="lobu_frontiermemory:generate",
                            evidence_type="lobu-saved-lessons", receipt_keys=("scope", "lobu_version"))
