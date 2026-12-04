from dataclasses import asdict
from io import BytesIO
from itertools import combinations
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import streamlit as st
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from round0_sections_solver import SectionSettings, read_bids, solve_term


def results_workbook(results, settings, filename, cohorts):
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    summary.append(["Term", "Status", "Sections", "Group limit", "Groups used", "Total overlap", "Details"])
    groups = workbook.create_sheet("Groups")
    groups.append(["Term", "Group", "Course acronym", "Course name", "Section", "Students"])
    pairs = workbook.create_sheet("Pairwise overlaps")
    pairs.append(["Term", "Group", "First acronym", "First course", "First section",
                  "Second acronym", "Second course", "Second section", "Shared students"])
    assignments = workbook.create_sheet("Student assignments")
    assignments.append(["Term", "Group", "Course acronym", "Course name", "Section", "Student ID"])
    parameters = workbook.create_sheet("Settings")
    parameters.append(["Setting", "Value"])
    parameters.append(["Workbook", filename])
    parameters.append(["Cohort sheets", ", ".join(cohorts)])
    for name, value in asdict(settings).items():
        parameters.append([name.upper(), value])

    for term, result in results.items():
        term_groups = result["groups"]
        summary.append([term, result["status"], result["section_count"], result["group_limit"],
                        len(term_groups) if term_groups else None, result.get("total_overlap"),
                        result.get("reason")])
        students = result.get("section_students", {})
        for number, group in enumerate(term_groups, start=1):
            for section in group:
                groups.append([term, number, *section, len(students[section])])
                for student in sorted(students[section]):
                    assignments.append([term, number, *section, student])
            for first, second in combinations(group, 2):
                pairs.append([term, number, *first, *second, len(students[first] & students[second])])

    for sheet in workbook:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column in sheet.columns:
            for cell in column:
                if isinstance(cell.value, str):
                    # Preserve uploaded labels and IDs as literal Excel text.
                    cell.data_type = "s"
            width = max(len(str(cell.value)) for cell in column if cell.value is not None)
            sheet.column_dimensions[column[0].column_letter].width = min(width + 3, 60)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def main():
    st.set_page_config(page_title="Round 0 Course Sections", layout="wide")
    st.title("Round 0 Course Sections")
    upload = st.file_uploader("Round 0 bidding workbook", type=["xlsx"])
    st.caption("Upload a course-wise Round 0 workbook, then select the cohort sheets and terms to solve.")

    defaults = SectionSettings()
    with st.sidebar:
        st.header("Solver settings")
        settings = SectionSettings(
            max_overlap=st.slider("Maximum shared students per pair", 0, 500, defaults.max_overlap),
            split_above=st.slider("Split courses above this many bidders", 1, 500, defaults.split_above),
            max_n_groups=st.slider("Maximum groups per term", 1, 100, defaults.max_n_groups),
            max_group_size=st.slider("Maximum sections per group", 1, 100, defaults.max_group_size),
            max_solve_seconds=st.slider("Solve time per term (seconds)", 1, 600, defaults.max_solve_seconds),
            expand_group_limit_to_fit=st.select_slider(
                "Expand group limit to fit sections", options=[False, True],
                value=defaults.expand_group_limit_to_fit,
                format_func=lambda enabled: "On" if enabled else "Off",
            ),
        )
    if upload is None:
        st.session_state.pop("round0_results", None)
        return

    try:
        workbook = load_workbook(BytesIO(upload.getvalue()), read_only=True, data_only=True)
        try:
            default_cohorts = [name for name in ("MBA", "MBA BA", "MBA HR") if name in workbook.sheetnames]
            cohorts = st.multiselect("Cohort sheets", workbook.sheetnames,
                                     default=default_cohorts or workbook.sheetnames)
            bids_by_term = read_bids(workbook, cohorts)
        finally:
            workbook.close()
    except (OSError, BadZipFile, InvalidFileException, KeyError, ParseError, ValueError) as error:
        st.error(f"Could not read the bidding workbook. {error}")
        return

    if not bids_by_term:
        st.info("Select cohort sheets with course rows under term headings.")
        return

    terms = st.multiselect("Terms", list(bids_by_term), default=list(bids_by_term))
    run_inputs = (upload.file_id, tuple(cohorts), tuple(terms), settings)
    if st.button("Run solver", type="primary", disabled=not terms):
        results = {}
        progress = st.progress(0)
        for index, term in enumerate(terms, start=1):
            progress.progress((index - 1) / len(terms), text=f"Solving {term}")
            results[term] = solve_term(bids_by_term[term], settings)
        progress.empty()
        spreadsheet = results_workbook(results, settings, upload.name, cohorts)
        st.session_state.round0_results = (run_inputs, results, spreadsheet)

    saved_run = st.session_state.get("round0_results")
    if saved_run is None or saved_run[0] != run_inputs:
        return
    _, results, spreadsheet = saved_run
    st.subheader("Results")
    st.dataframe([
        {"Term": term, "Status": result["status"], "Sections": result["section_count"],
         "Group limit": result["group_limit"], "Groups used": len(result["groups"]) or None,
         "Total overlap": result.get("total_overlap"), "Details": result.get("reason", "")}
        for term, result in results.items()
    ], hide_index=True)
    st.download_button(
        "Download results workbook",
        spreadsheet,
        file_name="round0_sections_results.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


if __name__ == "__main__":
    main()
