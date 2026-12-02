# minimal stubs for the parts of onnxruntime we use (the real package has no type hints)
from collections.abc import Sequence
from typing import Any

import numpy as np
from numpy.typing import NDArray

class SessionOptions:
    intra_op_num_threads: int
    inter_op_num_threads: int
    log_severity_level: int
    def add_session_config_entry(self, config_key: str, config_value: str) -> None: ...

class NodeArg:
    name: str
    shape: list[Any]

class InferenceSession:
    def __init__(self, path_or_bytes: str, sess_options: SessionOptions | None = None, providers: Sequence[str] | None = None) -> None: ...
    def get_inputs(self) -> list[NodeArg]: ...
    def get_outputs(self) -> list[NodeArg]: ...
    def run(self, output_names: Sequence[str] | None, input_feed: dict[str, NDArray[np.float32]]) -> list[NDArray[np.float32]]: ...
