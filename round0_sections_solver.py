from dataclasses import dataclass
from itertools import combinations
from numbers import Real

from ortools.sat.python import cp_model


@dataclass(frozen=True)
class SectionSettings:
    max_overlap: int = 12
    split_above: int = 70
    max_n_groups: int = 10
    expand_group_limit_to_fit: bool = True
    max_group_size: int = 4
    max_solve_seconds: int = 60


def read_bids(workbook, cohort_sheets):
    bids_by_term = {}
    for sheet_name in cohort_sheets:
        rows = workbook[sheet_name].iter_rows(min_row=2, values_only=True)
        header = next(rows, ())
        student_columns = [
            (index, str(student_id).strip())
            for index, student_id in enumerate(header[7:], start=7)
            if isinstance(student_id, str) and student_id.strip().startswith("MBA/")
        ]
        if not student_columns:
            raise ValueError(f"No student columns found in {sheet_name}.")

        term = None
        for row in rows:
            marker, course_name, acronym = row[:3]
            if isinstance(marker, str) and marker.strip().startswith("Term "):
                term = marker.strip()
                bids_by_term.setdefault(term, {})
                continue
            if term is None or not course_name or not acronym:
                continue

            course = (str(acronym).strip(), str(course_name).strip())
            bidders = bids_by_term[term].setdefault(course, set())
            for index, student_id in student_columns:
                credits = row[index]
                if isinstance(credits, Real) and not isinstance(credits, bool) and credits > 0:
                    bidders.add(student_id)
    return {term: courses for term, courses in bids_by_term.items() if courses}


def solve_term(course_bids, settings):
    sections_by_course = {
        course: [
            (*course, number)
            for number in range(1, 3 if len(bidders) > settings.split_above else 2)
        ]
        for course, bidders in sorted(course_bids.items())
    }
    sections = [section for offered in sections_by_course.values() for section in offered]
    minimum_groups = -(-len(sections) // settings.max_group_size)
    group_limit = (
        max(settings.max_n_groups, minimum_groups)
        if settings.expand_group_limit_to_fit else settings.max_n_groups
    )
    summary = {"section_count": len(sections), "group_limit": group_limit}
    if minimum_groups > group_limit:
        return dict(summary, status="INFEASIBLE", groups=[], reason="Insufficient group capacity.")

    model = cp_model.CpModel()
    group_of = {
        section: model.NewIntVar(0, group_limit - 1, f"group_{index}")
        for index, section in enumerate(sections)
    }
    for group in range(group_limit):
        members = []
        for index, section in enumerate(sections):
            in_group = model.NewBoolVar(f"in_group_{index}_{group}")
            model.Add(group_of[section] == group).OnlyEnforceIf(in_group)
            model.Add(group_of[section] != group).OnlyEnforceIf(in_group.Not())
            members.append(in_group)
        model.Add(sum(members) <= settings.max_group_size)

    # A split course uses one Boolean per student. Its two literals represent
    # the student's two possible sections and enforce exactly one assignment.
    choices = {}
    for index, (course, offered) in enumerate(sections_by_course.items()):
        if len(offered) == 1:
            continue
        bidders = sorted(course_bids[course])
        first_section = {
            student: model.NewBoolVar(f"first_section_{index}_{position}")
            for position, student in enumerate(bidders)
        }
        choices[offered[0]] = first_section
        choices[offered[1]] = {
            student: assigned.Not() for student, assigned in first_section.items()
        }
        model.AddLinearConstraint(sum(first_section.values()), 1, len(bidders) - 1)

        # Interchanging section labels gives the same solution.
        model.Add(group_of[offered[0]] <= group_of[offered[1]])

    costs = []
    for first_course, second_course in combinations(sections_by_course, 2):
        shared = sorted(course_bids[first_course] & course_bids[second_course])
        if not shared:
            continue

        for first in sections_by_course[first_course]:
            for second in sections_by_course[second_course]:
                first_choices = choices.get(first)
                second_choices = choices.get(second)
                if first_choices is None and second_choices is None and len(shared) > settings.max_overlap:
                    model.Add(group_of[first] != group_of[second])
                    continue

                together = model.NewBoolVar("")
                model.Add(group_of[first] == group_of[second]).OnlyEnforceIf(together)
                model.Add(group_of[first] != group_of[second]).OnlyEnforceIf(together.Not())

                if first_choices is None and second_choices is None:
                    costs.append(len(shared) * together)
                    continue

                # Count a shared student only when these specific sections
                # are in the same group and the student attends both.
                pair_costs = []
                for student in shared:
                    conditions = [together]
                    if first_choices is not None:
                        conditions.append(first_choices[student])
                    if second_choices is not None:
                        conditions.append(second_choices[student])
                    overlap = model.NewBoolVar("")
                    model.AddBoolAnd(conditions).OnlyEnforceIf(overlap)
                    model.AddBoolOr([condition.Not() for condition in conditions]).OnlyEnforceIf(overlap.Not())
                    pair_costs.append(overlap)
                if len(shared) > settings.max_overlap:
                    model.Add(sum(pair_costs) <= settings.max_overlap)
                costs.extend(pair_costs)

    model.Minimize(sum(costs))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 8
    solver.parameters.max_time_in_seconds = settings.max_solve_seconds
    status = solver.Solve(model)
    result = dict(summary, status=solver.StatusName(status), groups=[])
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return result

    groups = [[] for _ in range(group_limit)]
    section_students = {}
    for section in sections:
        groups[solver.Value(group_of[section])].append(section)
        section_students[section] = (
            {student for student, assigned in choices[section].items() if solver.Value(assigned)}
            if section in choices else set(course_bids[section[:2]])
        )

    return dict(
        result,
        groups=[group for group in groups if group],
        section_students=section_students,
        total_overlap=int(round(solver.ObjectiveValue())),
    )
