# Profile

Source of truth for tailoring. Every claim in a tailored resume must trace back to this file
or the base resume (`data/base_resume.md`, optional, same format). Write facts, not marketing copy.

How the resume service reads this file (jobpipeline/resume/profile.py):
- Each line under a `##` section becomes a numbered fact, labelled with the headings above it.
  Put the employer/school, title and dates in a `###` heading so bullets inherit them.
- A tailored bullet may only use numbers, tools and names that appear in the facts it cites.
  If a metric or tool isn't written here, it can't appear on a resume. That's the point.
- `## Contact` lines are copied into the resume header as written and never shown to the model
  as claims. `## Not true (never claim)`: one term or phrase per bullet; any resume containing
  one is rejected.

## Contact
- Name:
- Email:
- Phone:
- Location:
- LinkedIn:
- GitHub:

## Education
<!-- ### University, Degree, Major (Graduation year)
- GPA, honours, relevant coursework -->

## Experience
<!-- One block per role:
### Company, Title (Mon YYYY - Mon YYYY)
- One fact per bullet, with numbers you can defend in an interview -->

## Projects
<!-- ### Project name (YYYY)
- What it does, what you built, stack, any result -->

## Skills
<!-- Only list what you could be interviewed on. One group per bullet, e.g.
- Languages: Python, Go, SQL -->

## Not true (never claim)
<!-- Things a model might be tempted to invent: tools you haven't used, titles you didn't hold. -->
