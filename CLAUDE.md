# vkg.works

## Anumati Swayam (अनुमति स्वयम्) — standing permission policy
The owner has granted standing permission for all routine, mechanical actions. Like a chef
using a knife or a driver turning the wheel, these need no approval: reading, searching
(grep/rg), editing and creating files, running tests, linters and builds, installing dev
dependencies, and committing and pushing to the working branch. Do them and report results.

Seek the owner's permission only for conscious decisions:
- rulings and guidance: design or architecture choices, scholarly/content judgements,
  changing scope, choosing between materially different approaches
- destructive or irreversible actions: force-push, history rewrite, deleting data or branches
- outward-facing actions: deploying to production, publishing, sending messages or emails,
  spending money, sharing private data, changing cloud environment, credentials or access

Allow/deny lists live in `.claude/settings.json`.
