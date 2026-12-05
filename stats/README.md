# Account stats (views / growth)

Two sources, so the daily check still works when the owner's PC is off:

1. PC task (full numbers, needs PC on + logged-in browser): follows `pc_task_prompt.md`,
   writes `stats/stats.json` and pushes it. Source = "pc".
2. Cloud fallback (public numbers only, needs tiktok.com / instagram.com allowed in the cloud
   environment's network settings): the daily cloud check reads public pages and appends to
   `stats/stats.json`. Source = "public". Instagram often hides counts when logged out.

If `updated_at` is older than 36 h the daily report says "stats not updated (PC off?)" and
falls back to public numbers if reachable. It is NOT counted as a problem on its own.
