from typing import Dict, List, Optional
from gurobi_logtools.parsers.presolve import PresolveParser
from gurobi_logtools.parsers.quality import QualityParser
from gurobi_logtools.parsers.single_log_base import SingleLogBase
from gurobi_logtools.parsers.util import (
    float_pattern,
    ParseResult,
    Parser,
    typeconvert_groupdict,
)
import re


class ObjNLogParser(SingleLogBase):
    """This class parses one single log file.

    It expects parse to be called once for each line in a log file.
    """

    _add_model_type = False

    def get_summary(self):
        summary = super().get_summary()
        if "Runtime" in summary:
            summary["CumulativeRuntime"] = summary.pop("Runtime")
        return summary

    def get_progress(self, section):
        progress = super().get_progress(section).copy()
        objn = self.header_parser._summary.get("ObjNPass", 0)
        for update in progress:
            update["ObjNPass"] = objn
        return progress


class InitialPresolveParser(PresolveParser):
    # The pattern indicating the initialization of the parser
    presolve_start_pattern = re.compile(
        r"Multi-objectives: applying initial presolve\s?...",
    )

    # Possible intermediate patterns to be parsed
    presolve_intermediate_patterns = [
        re.compile(
            r"Presolved: (?P<PresolvedNumConstrs>\d+) (R|r)ows, (?P<PresolvedNumVars>\d+) (C|c)olumns, (?P<PresolvedNumNZs>\d+) (N|n)on(Z|z)ero(e?)s",
        ),
        re.compile(r"Presolve time: (?P<PresolveTime>[\d\.]+)s"),
    ]

    # Special case: model solved by presolve
    presolve_all_removed = re.compile(r"Presolve: All rows and columns removed")


class MultiObjParser(Parser):
    _InitialPresolveParser = InitialPresolveParser
    _ObjNLogParser = ObjNLogParser

    start_patterns = [
        re.compile(
            r"Multi-objectives: starting optimization.*with (?P<NumObjPassesPlanned>\d+) objectives\s?...$",
        ),
        re.compile(
            r"Multi-objectives: starting optimization.*with (?P<NumObj>\d+) objectives \((?P<NumObjPassesPlanned>\d+) combined\)\s?...$"
        ),
    ]

    termination_pattern = re.compile(
        rf"Multi-objectives: (?:solved|(?P<Stopped>stopped)) in (?P<Runtime>{float_pattern}) seconds \((?P<Work>{float_pattern}) work units\)(, solution count (?P<SolCount>\d+))?",
    )

    def __init__(self):
        # Parsers in sequence
        self.initial_presolve_parser = self._InitialPresolveParser()

        # State
        self._started = False
        self._terminated = False
        self._stopped = False
        self._summary = {}
        self.parser: Parser = self.initial_presolve_parser
        self.subsequent: ObjNLogParser = self._ObjNLogParser()
        self.objn_parsers = []
        self.quality_parser = QualityParser()

    def parse(self, line: str) -> ParseResult:
        if self._terminated:
            # After termination, only the overall solution quality statistics
            # belong to this parser. Lines must not be forwarded to the ObjN
            # parsers, since their header parsers would otherwise swallow the
            # header of a subsequent log in the same file.
            return self.quality_parser.parse(line)

        if not self._started:
            for pattern in self.start_patterns:
                match = pattern.match(line)
                if match:
                    # The start line encodes information that should be stored
                    self._started = True
                    parse_result = typeconvert_groupdict(match)
                    if "NumObj" not in parse_result:  # pure hierarchical model
                        parse_result["NumObj"] = parse_result["NumObjPassesPlanned"]
                    self._summary.update(parse_result)
                    return ParseResult(parse_result)
            return ParseResult(matched=False)

        match = self.termination_pattern.match(line)
        if match:
            parse_result = typeconvert_groupdict(match)
            self._stopped = parse_result.pop("Stopped", None) is not None
            self._summary.update(parse_result)
            self._terminated = True
            return ParseResult(parse_result)

        if parse_result := self.quality_parser.parse(line):
            return parse_result

        if not (parse_result := self.parser.parse(line)):
            assert not self.subsequent.started
            if parse_result := self.subsequent.parse(line):
                # The current parser did not match but an empty parser
                # matched a header line.
                self.objn_parsers.append(self.subsequent)
                self.parser = self.subsequent
                self.subsequent = self._ObjNLogParser()

        if self._started and not self._terminated:
            # We haven't matched the line, but if we return matched=False then
            # the other parsers may match it
            return ParseResult(matched=True)

        return parse_result

    def _get_status(self, passes: List[Dict]) -> Optional[str]:
        """Return the status of the run, for logs that don't state it at the end.

        If there is a line with the overall reason, it follows the termination line
        and is handled by the TerminationParser, which takes precedence.
        """
        if not self._stopped:
            # "solved" without a solution means e.g. infeasible, not optimal.
            return "OPTIMAL" if self._summary.get("SolCount") else None
        status = passes[-1].get("Status") if passes else None
        # An optimal pass can't be the reason for stopping, so the log is truncated.
        return status if status != "OPTIMAL" else None

    def _get_num_passes(self, passes: List[Dict], model_type: str) -> int:
        """Return the value of Gurobi's NumObjPasses attribute.

        It counts the passes that were started, except that for an LP, the last one
        only counts if it is optimal. Models with e.g. SOS constraints have the type
        LP too, but are solved as a MIP, which shows in the node count.
        """
        if (
            passes
            and model_type == "LP"
            and "NodeCount" not in passes[-1]
            and passes[-1].get("Status") != "OPTIMAL"
        ):
            return len(passes) - 1
        return len(passes)

    def get_summary(self, model_type: str = "") -> Dict:
        if not self._started:
            return {}
        summary = {
            **self._summary,
            **self.initial_presolve_parser.get_summary(add_model_type=False),
            **self.quality_parser.get_summary(),
        }
        if self._terminated:
            passes = self.get_objn_summaries()
            summary["NumObjPasses"] = self._get_num_passes(passes, model_type)
            if status := self._get_status(passes):
                summary["Status"] = status
        return summary

    def get_objn_summaries(self):
        return [parser.get_summary() for parser in self.objn_parsers]

    def get_objn_progress(self, section):
        progress = []
        for parser in self.objn_parsers:
            objn_progress = parser.get_progress(section)
            progress.extend(objn_progress)
        return progress
