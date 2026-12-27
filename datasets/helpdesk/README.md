# Help desk tickets (fictional)

20,000 English IT help desk tickets over two years (21 December 2024 to 20 December 2026) of an invented company with
1,500 employees. For trying out search on meaning, text AI functions, quality checks, masking and dashboards.

```bash
docker run --rm -v "$PWD":/d -w /d localspark-lakehouse-notebook python generate.py
```

Run it in this folder; the files land in `data/` (not in git). The same `--seed` (default 42) gives the same data;
`--tickets` changes the size.

| File | Rows | Content |
|---|---|---|
| `tickets.parquet`, `tickets.csv` | 20,000 | one row per ticket (`ticket_id`) |
| `ticket_comments.parquet` | about 50,000 | the conversation; `is_internal` = not visible to the requester |
| `employees.parquet` | 1,500 | requesters: `tickets.requester_id` = `employee_id` |
| `agents.parquet` | 40 | help desk staff: `tickets.agent_id` = `agent_id` |
| `ticket_labels.parquet` | 19,960 | the answer key: real problem, major incident and planted error per ticket |

`due_at` is the target time: Urgent 4 h, High 24 h, Medium 72 h, Low 168 h after `created_at` (calendar hours).
Open tickets have no `resolved_at`. `satisfaction` is 1-5 and filled for about 40% of the solved tickets.

## What is hidden in it (spoilers)

- Mondays are busiest, weekends almost empty, fewer tickets in summer and around Christmas, slow growth.
- Three major incidents: VPN (11 March 2025), email (6 October 2025), Wi-Fi in Utrecht (3-4 June 2026).
- The team Applications is late far more often than the others and gets lower scores.
- The same problem is described in different words: many VPN tickets never contain "VPN".
- Names, phone numbers and employee numbers also occur inside the free text.

| Planted error | Tickets |
|---|---|
| `category` missing | 100 |
| `resolved_at` before `created_at` | 80 |
| same person reports the same thing twice (two ticket ids) | 60 |
| exact duplicate row (same ticket id) | 40 |
| `satisfaction` outside 1-5 | 40 |
| `requester_id` that does not exist | 40 |
| `category` misspelled or with a stray space | 40 |

## Origin

Everything is invented: addresses use `example.com`, phone numbers the UK range reserved for fiction. Topics and writing
styles were modelled on two public synthetic datasets, both MIT licensed: `Console-AI/IT-helpdesk-synthetic-tickets` and
`ameau01/synthetic-it-support-tickets` (Hugging Face). No ticket was copied from them.
