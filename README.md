# Provider Search

Streamlit accepts a single question about Neon’s `public."New_provider"` table. The saved `DATABASE_URL` in `test/.env` supplies the connection. The contact requirement and search vocabulary live in `provider_knowledge.py`.

```powershell
Set-Location 'C:\Users\91630\Downloads\DataAgent\test'
.\.venv\Scripts\python.exe -m streamlit run .\app.py --server.address 127.0.0.1
```

Example questions:

- Show the Registered Nurse or RN in Alabama.
- Show providers in Alabama who have resumes.
- How many Registered Nurses in Alabama have resumes?

Every result requires a nonblank email or phone. Listings show up to 25 providers and include their email and phone columns. Select **Show all columns** to load the full records for that page directly from Neon. A count question with a state runs an exact count. A stored resume means a nonblank resume URL or nonempty structured resume sections.

The agent retrieves the relevant code-owned policies, translates the request into supported filters, and executes parameterized read-only SQL. Recognized searches such as “Show Registered Nurses in Alabama” are planned locally. More open-ended requests such as “Which Alabama cities have the most Registered Nurses with stored resumes?” go to OpenAI with the relevant policy text. The model returns a structured lookup or breakdown. DataAgent validates that plan, runs the query locally, and displays the result. Neon credentials, schema metadata, and result rows stay in DataAgent.

For model-assisted questions, set `LLM_BASE_URL=https://api.openai.com/v1`, `LLM_MODEL=gpt-6.2-sol`, and `LLM_API_KEY` in `.env`. Simple searches remain available independently of OpenAI. For exact counts and city or credential breakdowns, include a state.

### When this helps

For a fixed report, SQL already does the job. The question interface helps when people ask the same question in different words or combine filters such as role, location, and resume status. The retrieved policies supply shared definitions and defaults, and SQL still performs the lookup. Update the code-owned policies when the organization changes those definitions.

```mermaid
flowchart LR
  A[Question] --> B[Retrieve code-owned policies]
  B --> C[Local lookup or OpenAI structured plan]
  C --> D[Validate plan and run read-only Neon SQL]
  D --> E[Answer and matching providers]
```
