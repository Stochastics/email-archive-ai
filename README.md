# Local Gmail archive

The program downloads Gmail using read-only access and stores the original messages on disk. It classifies mail with a local or OpenAI model and searches the archive locally. It requires Python 3.11 or newer on macOS or Linux.

## 1. Set up read-only Gmail access

```sh
cd email-archive
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -m 700 -p secrets
```

1. Create or select a project in [Google Cloud Console](https://console.cloud.google.com/) and [enable the Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
2. In **Google Auth platform**, set up **Branding** and **Audience**. For a personal Gmail account, choose **External** if prompted. If you use **Testing**, add your Gmail address under **Test users**.
3. Under **Data Access**, add `https://www.googleapis.com/auth/gmail.readonly`. Under **Clients**, create an OAuth client with application type **Desktop app**.
4. Download the OAuth client JSON and save it as `secrets/credentials.json` inside this folder. Then run the following commands and choose your Gmail account in the browser.

```sh
chmod 600 secrets/credentials.json
python -m email_archive auth
```

The OAuth token is stored under `secrets/`. External apps in Testing can lose authorization after seven days. Run `python -m email_archive auth --reauthorize` and resume if Google expires or revokes access. [Google's Gmail setup guide](https://developers.google.com/workspace/gmail/api/quickstart/python) · [Google Auth audience and testing](https://support.google.com/cloud/answer/15549945)

## 2. Download and verify

```sh
python -m email_archive download
python -m email_archive verify
```

Run `download` again after an interruption. The program saves listing checkpoints and completed messages as it goes. It scans Sent, Drafts, Spam, and Trash and saves a single original per Gmail message ID. Drafts include the Gmail draft ID as well as the current message ID. Gmail labels reflect when each message was downloaded.

`verify` compares your archive to a fresh Gmail inventory and checks the database, original file hashes, MIME parsing, and extracted attachments. The report describes Gmail as of the snapshot it checked and lists any messages or draft versions that disappeared before download. If the mailbox changed, run `download --refresh` and then `verify` again. Use `download --repair` to find and refetch missing or damaged files still available in Gmail. When the report says `integrity_verified` but lists original MIME warnings, you can verify a second copy while you review the flagged messages and attachments. Keep those warnings pending for any future Gmail cleanup. [Gmail message listing](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/list) · [Gmail drafts](https://developers.google.com/workspace/gmail/api/guides/drafts)

| Path | What it holds |
| --- | --- |
| `originals/YYYY/MM/` | Byte-for-byte Gmail `.eml` files with original headers and MIME attachments. |
| `attachments/` | Extracted copies. Original filenames are recorded in the manifest and shown in the browser. |
| `database/archive.sqlite3` | Checkpoints, message and thread metadata, search indexes, classifications, and review decisions. |
| `manifests/` | Export status, paginated inventory results by message ID, file hashes, and verification reports. |
| `categories/` and `review/` | Browse folders with links to the original messages. Rebuild them with `python -m email_archive views`. |

## 3. Build a taxonomy and classify your mail

Start the browser interface any time after downloading. It builds the keyword index when it starts.

```sh
python -m email_archive serve
```

Open [the local archive](http://127.0.0.1:8765). Search subjects, senders, recipients, message bodies, and attachment filenames. Filter by Gmail label, date, category, tag, decision, or attachment. Open a conversation to download the original or its attachments, preview plain text and supported image attachments, or record a local review decision.

Optionally create `review/priorities.txt` in the archive folder. Write a few lines about what you want to keep, what you consider routine noise, and what the model should flag for review. For example, you might say to keep receipts and account security notices, and to flag routine sale announcements as junk candidates. These preferences guide the proposed taxonomy and individual decisions.

### Use GPT-6.2 Sol

Create an OpenAI API key with model access. On macOS with zsh, enter the key at the hidden prompt below. The model receives the text needed for the task, including message excerpts and relevant thread context. Original files and attachment content stay on disk. Requests set `store: false`. Standard API abuse-monitoring retention may still apply. [OpenAI API setup](https://developers.openai.com/api/docs/quickstart) · [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data)

```sh
read -rs 'OPENAI_API_KEY?OpenAI API key: '
echo
export OPENAI_API_KEY
python -m email_archive propose-taxonomy --model gpt-6.2-sol
```

Open **Taxonomy** in the browser. You can edit the categories in `review/taxonomy-proposal.json` before using them. Then run a separate classification sample. It uses messages outside the taxonomy sample when available.

```sh
python -m email_archive sample --model gpt-6.2-sol --use-proposed-taxonomy --size 40
```

Open **Classification sample** in the browser or read `review/classification-sample.json`. It shows categories, tags, suggested Keep / Review / Junk candidate decisions, confidence, reasons, and estimated runtime and API fees. Open the originals for any questionable junk suggestions before approving the sample. The cost estimate uses measured token counts and standard uncached rates. [OpenAI model prices](https://developers.openai.com/api/docs/models)

After reviewing the sample, replace `YOUR_CODE` with its approval code. Repeat the command to process another 250 new messages, or omit `--limit` to finish in one run. Classification uses nearby thread messages and attachment filenames for context. Long bodies are excerpted for classification.

```sh
python -m email_archive classify --model gpt-6.2-sol --approve-sample YOUR_CODE --limit 250
```

You can also choose `gpt-6-luna` or `gpt-6.2-astra`. Use the same model and `--thinking` option for the sample and full classification. To reclassify after changing the model, taxonomy, or priorities, generate and review a new sample. Human review decisions are saved separately and carry forward.

### Run locally with Ollama

Install [Ollama](https://ollama.com/download). Quit any running Ollama app, then start it from a separate terminal in local-only mode.

```sh
OLLAMA_NO_CLOUD=1 ollama serve
```

To use the local classification model, run `ollama pull qwen3:14b`, then omit `--model` from the taxonomy, sample, and classification commands above. The sample still estimates runtime and the model API fee is $0. [Ollama local-only settings](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features) · [Qwen3 14B](https://ollama.com/library/qwen3:14b)

Semantic search uses local Ollama embeddings with either classification provider.

```sh
ollama pull qwen3-embedding:0.6b
python -m email_archive index --semantic
```

Leave Ollama running and choose **Semantic** in the search form. Open **Junk candidates** to review model suggestions.

## 4. Verify a second copy

Run `verify` until it confirms Gmail coverage and file integrity. In the browser, open a sample of original messages and attachments in their usual apps. Check any messages with original MIME warnings before preparing Gmail cleanup. Stop the browser with Ctrl-C and wait for any other archive commands to finish. Copy the archive to another drive, replacing the example path below.

```sh
backup="/Volumes/YourBackupDrive/GmailArchive"
mkdir -p "$backup"
rsync -a originals attachments database manifests taxonomy.json "$backup/"
python -m email_archive verify-backup "$backup"
```

The backup check verifies that the copy is independent and contains matching manifests, message records, and readable originals and attachments. Check `manifests/backup-verification.json` for the result. Copy `review/` to preserve your priorities, chosen taxonomy, and sample report. You can also copy `categories/` to preserve the folder views.

Gmail deletion is a separate future step. It requires a current verified export, a checked second backup, and your explicit approval of the exact Gmail IDs. The OAuth scope used here is read-only.

### Back up to S3

With the AWS CLI configured, select the profile for your backup account:

```sh
python -m email_archive backup-s3 --profile default --region us-east-2
```

The command uses a dedicated bucket named `gmail-archive-<account-id>-<region>`. It checks bucket ownership, all four Block Public Access settings, and default encryption before uploading. It downloads the snapshot to a temporary folder and records the restore check and S3 location in `manifests/backup-verification.json`. This needs temporary local space for a full copy of the archive.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests use synthetic emails and simulated Gmail and Ollama responses. The Git ignore rules allowlist code, tests, and taxonomy files. Credentials and data directories are private.
