# Upload a PDF and summarize its text

This example requires the [0.8.22 API](../../0.8.22.md). It creates a session, uploads a one-page PDF, asks Composer to add an LLM step, obtains approval, runs the workflow and checks the resulting JSONL record. Each invocation retains a new session and sends document content to the configured model provider at the account’s expense.

## Run

Use Python 3 and curl 7.82 or later. The deployment needs local sign-in, an account with the pipeline user role, working Composer and advisor services and their configured prompt guards. The deployment must allow `blob_rows`, `pdf_rasterize` with text extraction, the `llm` transform with the `standard` profile and JSONL output through the `json` sink.

From this directory, set `ELSPETH_ORIGIN` to the deployment’s HTTPS origin and run:

```sh
umask 077
python3 replay.py "$ELSPETH_ORIGIN"
```

Enter the username and password at the prompts. For an existing private JSON credential file, pass `--login-file PATH` with the keys `username` and `password`. Both modes ask you to confirm the proposal, any prompt shield risk for `read_page`, the live prompt and any requested fanout separately. The new session remains available after logout.

## Follow the requests

| Stage | Request and result |
| --- | --- |
| Bind the input | Upload [input.pdf](input.pdf) as the multipart `file` part with media type `application/pdf`. Download the blob using the returned ID and compare the bytes and SHA-256. Import [input-workflow.yaml](input-workflow.yaml) with `source_blob_rows.documents.blob_ids` set to an array containing that ID. Bind `results.path` and `failures.path` through `sink_path_bindings`. |
| Ask Composer | Set `trust_mode` to `explicit_approve`. Submit the instruction with the imported state ID and a fresh operation UUID. Poll the saved operation for completion. The expected proposal adds a single `llm` node named `read_page`, taking `pages` as input and sending successes to `results` and errors to `failures`. |
| Review the proposal and risk | Review the proposed change before accepting it. If a prompt shield card accompanies the prompt for `read_page`, read its risk and input details. Only if you confirm does the client resolve that decision with `accepted_as_drafted` and fetch the pending cards again. The client stops if it encounters an unexpected card or topology. |
| Review the live prompt | Fetch the pending prompt card’s snapshot, display its authored surface and send the displayed `anchor` as `reviewed_anchor` after confirmation. |
| Run | Keep `new_state.id` from prompt approval. Validate and execute that revision, checking that it is still the session head before each launch request. If the head changes, review the updated workflow. Confirm any requested fanout scope before sending its acknowledgement. If the connection fails, the gateway times out or the response lacks a usable run ID, inspect `GET /api/sessions/{session_id}/runs` before another launch. |
| Verify | Poll the run ID, read terminal accounting, download the output named by the manifest and check its digest. The output must match the uploaded blob and document IDs, page number and source sentence. The summary must retain the kickoff day and time. |

The source sentence is **“The project kickoff is Thursday at 10 AM.”** Model wording may vary. The [independent client](replay.py) prints the extracted text, summary, digest and run ID on success.
