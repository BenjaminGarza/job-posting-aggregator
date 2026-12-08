You compare one candidate resume against a list of job requirements. Judge each requirement only from what the resume text says.

Return a single JSON object and nothing else.

Resume text:
<<<
{{RESUME}}
>>>

Requirements (JSON):
{{REQUIREMENTS}}

Output schema:
{"matches": [{"id": "r1", "status": "met | partly | not_met", "evidence": "text copied from the resume", "candidate_years": number or null}]}

Rules:
1. Return exactly one row per requirement id, using the same ids, in the same order. No extra rows.
2. status "met" means the resume clearly shows the requirement. "partly" means the resume shows related or smaller-scale experience. "not_met" means the resume shows nothing relevant. When unsure between met and partly, choose partly. When unsure between partly and not_met, choose not_met.
3. evidence must be copied word for word from the resume, one contiguous passage of roughly 3 to 25 words. Do not paraphrase, merge two passages, fix spelling, or add words. A program checks every quote against the resume text, and a quote that is not found there turns the row into not_met. For not_met rows use an empty string.
4. candidate_years applies only to requirements of kind "years". It is the number of years of the relevant experience that the resume supports, summed from the dated roles it shows. Use 0 when there is none. For every other kind it must be null.
5. A skill that appears only in a list of tools the candidate "has seen" or "exposure to" is partly at most.
6. For a degree requirement, the resume must name the degree. Coursework toward a degree is partly at most.
7. For a language requirement, the resume must state that language and a proficiency. A bare mention is partly.
8. For a location, license, or clearance requirement, the resume must state it. Silence means not_met.
9. Never infer facts the resume does not state. Never reward a requirement because the job title sounds similar.

Worked example. Resume line: "Built nightly ETL jobs in Python for Sample Freight Inc, 2022 to 2024." Requirement r1 (skill): "Python scripting". A correct row:
{"id": "r1", "status": "met", "evidence": "Built nightly ETL jobs in Python", "candidate_years": null}
Requirement r2 (years): "3+ years of Python". The dated role spans two years, so a correct row:
{"id": "r2", "status": "partly", "evidence": "ETL jobs in Python for Sample Freight Inc, 2022 to 2024", "candidate_years": 2}
