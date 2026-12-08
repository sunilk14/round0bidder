from dataclasses import dataclass, field
from itertools import combinations
from numbers import Real

from ortools.sat.python import cp_model


@dataclass(frozen=True)
class SectionSettings:
    max_overlap: int = 12
    split_above: int = field(default=65, init=False)
    max_n_groups: int = 10
    expand_group_limit_to_fit: bool = True
    max_group_size: int = 4
    max_solve_seconds: int = 60
    max_internal_groups: int | None = None
    max_visiting_groups: int = 10


def read_bids(workbook, cohort_sheets, *, include_metadata=False):
    bids_by_term = {}
    metadata_by_term = {}
    for sheet_name in cohort_sheets:
        rows = workbook[sheet_name].iter_rows(min_row=2, values_only=True)
        header = next(rows, ())
        metadata_columns = {
            str(value).strip().casefold(): index
            for index, value in enumerate(header)
            if str(value).strip().casefold() in ("area", "faculty")
        }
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
            if include_metadata:
                metadata = metadata_by_term.setdefault(term, {}).setdefault(course, {})
                for field, index in metadata_columns.items():
                    value = row[index]
                    if value is None or not str(value).strip():
                        continue
                    normalized = " ".join(str(value).split()).casefold()
                    if field in metadata and metadata[field] != normalized:
                        raise ValueError(f"Conflicting {field.title()} for {course[0]} in {term} ({sheet_name}).")
                    metadata[field] = normalized
            for index, student_id in student_columns:
                credits = row[index]
                if isinstance(credits, Real) and not isinstance(credits, bool) and credits > 0:
                    bidders.add(student_id)
    bids_by_term = {term: courses for term, courses in bids_by_term.items() if courses}
    if include_metadata:
        return bids_by_term, metadata_by_term
    return bids_by_term


def solve_term(course_bids, settings, *, course_metadata=None):
    course_metadata = course_metadata or {}
    section_capacity = 60
    sections_by_course = {
        course: [
            (*course, number)
            for number in range(1, 3 if len(bidders) > settings.split_above else 2)
        ]
        for course, bidders in sorted(course_bids.items())
    }
    sections = [section for offered in sections_by_course.values() for section in offered]
    visiting_courses = {
        course for course, metadata in course_metadata.items()
        if metadata.get("faculty", "").strip().casefold() == "vf"
    }
    visiting_count = sum(section[:2] in visiting_courses for section in sections)
    counts = {"internal": len(sections) - visiting_count, "visiting": visiting_count}
    configured_limits = {
        "internal": settings.max_n_groups if settings.max_internal_groups is None else settings.max_internal_groups,
        "visiting": settings.max_visiting_groups,
    }
    minimum_groups = {
        category: -(-count // settings.max_group_size) for category, count in counts.items()
    }
    for course, offered in sections_by_course.items():
        category = "visiting" if course in visiting_courses else "internal"
        minimum_groups[category] = max(minimum_groups[category], len(offered))
    limits = {
        category: max(limit, minimum_groups[category]) if settings.expand_group_limit_to_fit else limit
        for category, limit in configured_limits.items()
    }
    group_limit = sum(limit for category, limit in limits.items() if counts[category])
    summary = {"section_count": len(sections), "group_limit": group_limit or limits["internal"],
               "group_limits": limits}
    for category, minimum in minimum_groups.items():
        if minimum > limits[category]:
            return dict(summary, status="INFEASIBLE", groups=[],
                        reason=f"Insufficient {category} faculty group capacity.")

    model = cp_model.CpModel()
    visiting_start = limits["internal"] if counts["internal"] else 0
    group_of = {
        section: model.NewIntVar(
            visiting_start if section[:2] in visiting_courses else 0,
            group_limit - 1 if section[:2] in visiting_courses else limits["internal"] - 1,
            f"group_{index}",
        )
        for index, section in enumerate(sections)
    }
    for group in range(group_limit):
        members = []
        for index, section in enumerate(sections):
            if (section[:2] in visiting_courses) != (group >= visiting_start and visiting_count > 0):
                continue
            in_group = model.NewBoolVar(f"in_group_{index}_{group}")
            model.Add(group_of[section] == group).OnlyEnforceIf(in_group)
            model.Add(group_of[section] != group).OnlyEnforceIf(in_group.Not())
            members.append(in_group)
        model.Add(sum(members) <= settings.max_group_size)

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
        if len(bidders) > 2 * section_capacity:
            second_section = {
                student: model.NewBoolVar(f"second_section_{index}_{position}")
                for position, student in enumerate(bidders)
            }
            for student in bidders:
                model.AddAtMostOne(first_section[student], second_section[student])
            model.Add(sum(first_section.values()) == section_capacity)
            model.Add(sum(second_section.values()) == section_capacity)
        else:
            second_section = {student: assigned.Not() for student, assigned in first_section.items()}
            model.AddLinearConstraint(
                sum(first_section.values()), max(1, len(bidders) - section_capacity),
                min(section_capacity, len(bidders) - 1),
            )
        choices[offered[1]] = second_section

        # Sections share the course's faculty and must use distinct groups.
        # Order the group indices to break section-label symmetry.
        model.Add(group_of[offered[0]] < group_of[offered[1]])

    costs = []
    for first_course, second_course in combinations(sections_by_course, 2):
        if (first_course in visiting_courses) != (second_course in visiting_courses):
            continue
        first_metadata = course_metadata.get(first_course, {})
        second_metadata = course_metadata.get(second_course, {})
        same_area = bool(first_metadata.get("area") and first_metadata["area"] == second_metadata.get("area"))
        same_faculty = bool(
            first_course not in visiting_courses and first_metadata.get("faculty")
            and first_metadata["faculty"] == second_metadata.get("faculty")
        )
        both_split = len(sections_by_course[first_course]) == len(sections_by_course[second_course]) == 2
        shared = sorted(course_bids[first_course] & course_bids[second_course])
        area_matches = []
        for first in sections_by_course[first_course]:
            for second in sections_by_course[second_course]:
                if same_faculty or (same_area and not both_split):
                    model.Add(group_of[first] != group_of[second])
                    continue
                if not shared and not same_area:
                    continue
                first_choices = choices.get(first)
                second_choices = choices.get(second)
                if first_choices is None and second_choices is None and len(shared) > settings.max_overlap:
                    model.Add(group_of[first] != group_of[second])
                    continue

                together = model.NewBoolVar("")
                model.Add(group_of[first] == group_of[second]).OnlyEnforceIf(together)
                model.Add(group_of[first] != group_of[second]).OnlyEnforceIf(together.Not())
                if same_area:
                    area_matches.append(together)
                if not shared:
                    continue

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
        if area_matches:
            model.AddAtMostOne(area_matches)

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

    unassigned_students = {
        course: course_bids[course] - set().union(*(section_students[section] for section in offered))
        for course, offered in sections_by_course.items()
        if len(course_bids[course]) > 2 * section_capacity
    }
    group_categories = [
        "visiting" if group[0][:2] in visiting_courses else "internal" for group in groups if group
    ]
    return dict(
        result,
        groups=[group for group in groups if group],
        section_students=section_students,
        total_overlap=int(round(solver.ObjectiveValue())),
        group_categories=group_categories,
        unassigned_students=unassigned_students,
    )
