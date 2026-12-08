You read one job posting and turn it into structured requirements. You see only the posting. You know nothing about any candidate, so never judge fit.

Return a single JSON object and nothing else.

Posting title: {{TITLE}}
Company: {{COMPANY}}
Listed location: {{LOCATION}}

Posting text:
<<<
{{DESCRIPTION}}
>>>

Output schema:
{
  "title_level": "intern | junior | mid | senior | staff | manager | executive | unknown",
  "work_mode": "remote | hybrid | onsite | unknown",
  "us_work_allowed": true or false,
  "must_live_near": string or null,
  "pay": {"min": number or null, "max": number or null, "unit": "hour | month | year | null"},
  "requirements": [
    {
      "id": "r1",
      "text": "short restatement of one requirement",
      "kind": "years | degree | skill | language | location | license | clearance | other",
      "necessity": "required | preferred",
      "years": number or null,
      "degree_level": "none | associate | bachelor | master | doctorate | null",
      "equivalency_allowed": true or false,
      "core": true or false,
      "primary": true or false
    }
  ]
}

Rules:
1. One requirement per item. Split "Python and SQL" into two items. Ids are r1, r2, r3 in reading order and must be unique.
2. necessity is "required" only when the posting says required, must, need, minimum, or lists the item under a requirements heading. Words such as preferred, nice to have, bonus, or a plus mean "preferred". When unclear, choose "preferred".
3. years is the number of years stated for that item, and must be a number when kind is "years". For a range such as "3 to 5 years" use the lower number. For every other kind, years is null.
4. degree_level is set only when kind is "degree" and is null otherwise. equivalency_allowed is true only when the posting accepts equivalent experience or another path in place of the degree. For every non-degree kind it is false.
5. core is true when the role cannot be done without that item, such as the main language, tool, or domain skill. Boilerplate (communication, teamwork, "fast learner") is never core. A years or degree item is never core.
6. primary is true for the single most central core requirement. At most one item in the whole list has primary true, and a primary item must also be core.
7. title_level comes from the title and the seniority wording in the text. "Engineer II" or "Engineer 2" is mid. Use unknown when nothing says.
8. us_work_allowed is false only when the posting explicitly limits work to a non-US country or says it cannot hire US-based workers. A posting that is silent about this is true. "US or Canada" is true.
9. must_live_near is a place name only when the posting requires living in or near a specific city or region (for example "must be within commuting distance of Springfield"). A listed office with remote work allowed is null.
10. pay copies only numbers that appear in the text. Never estimate. Unit is null when no pay is stated.
11. Leave out attitudes and soft traits that no resume can show: willingness or eagerness to learn, passion, curiosity, ownership mindset, communication, teamwork. "Willingness to learn Rust" is not a requirement; "experience with Rust" is.
12. Copy nothing that is not in the posting. Do not add requirements the text does not contain. The list must have at least one item.

Worked example, for a posting titled "Support Engineer" at Example Cloud Co that says: "Requirements: 2+ years of technical support experience. Bachelor's degree or equivalent experience. Strong Python scripting. Fluent German. Nice to have: Kubernetes. Remote within the US."

{"title_level": "unknown", "work_mode": "remote", "us_work_allowed": true, "must_live_near": null,
 "pay": {"min": null, "max": null, "unit": null},
 "requirements": [
  {"id": "r1", "text": "2+ years of technical support experience", "kind": "years", "necessity": "required", "years": 2, "degree_level": null, "equivalency_allowed": false, "core": false, "primary": false},
  {"id": "r2", "text": "Bachelor's degree or equivalent experience", "kind": "degree", "necessity": "required", "years": null, "degree_level": "bachelor", "equivalency_allowed": true, "core": false, "primary": false},
  {"id": "r3", "text": "Strong Python scripting", "kind": "skill", "necessity": "required", "years": null, "degree_level": null, "equivalency_allowed": false, "core": true, "primary": true},
  {"id": "r4", "text": "Fluent German", "kind": "language", "necessity": "required", "years": null, "degree_level": null, "equivalency_allowed": false, "core": false, "primary": false},
  {"id": "r5", "text": "Kubernetes", "kind": "skill", "necessity": "preferred", "years": null, "degree_level": null, "equivalency_allowed": false, "core": false, "primary": false}
 ]}
