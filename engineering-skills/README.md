# Engineering skills

This self-contained bundle contains five PipelineDoctor-specific skills and eleven standalone engineering workflow skills. No external skill repository is required. These are coding-agent skills, not runtime investigator instructions. Example `.pipelinedoctor/` files are templates for the supported runtime context and policy (schema v1); see the README section "Team context and policy".

## Install

From the repository root, run `bash engineering-skills/install.sh .`. The installer copies the skills to `.cursor/skills`, `.agents/skills`, and `.claude/skills`, preserves conflicting files and adds a Claude contract if missing. Start a fresh agent session. Alternatively read `engineering-skills/skills/<name>/SKILL.md` directly.

Follow AGENTS.md for skill selection and verification. Independent review requires actual worker support; disclose unavailable workers.
