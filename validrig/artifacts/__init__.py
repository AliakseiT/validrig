# SPDX-License-Identifier: Apache-2.0
"""Derived artifacts: the input contract and the validation report."""

from validrig.artifacts.contract import extract_contract
from validrig.artifacts.report import (
    build_validation_report,
    evaluate_acceptance,
    render_report_json,
)

__all__ = [
    "extract_contract",
    "build_validation_report",
    "evaluate_acceptance",
    "render_report_json",
]
