# Neurocode Tree

AI-powered interactive codebase visualizer. Point it at any GitHub repo and get a feature-first, drill-down tree — from high-level architecture all the way down to individual functions.

## Quick Start

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

Requires Python 3.9+ and `git` on your PATH.

### 2. Set up your OpenAI key

```bash
cp .env.example .env
```

Edit `.env` and add your key:

```
OPENAI_API_KEY=sk-your-key-here
OPENAI_MODEL=gpt-4o-mini
```

### 3. Generate the tree

```bash
python treemain.py https://github.com/owner/repo.git
```

This clones the repo, parses all source files, calls OpenAI to build a feature-first hierarchy with descriptions, and writes `tree.json`.

### 4. View it

```bash
python -m http.server 8000
```

Open [http://localhost:8000/tree.html](http://localhost:8000/tree.html).

## How to Use

- **Click** a node to drill into its children.
- **Back** button or breadcrumb to navigate up.
- **Shift+click** a node to open the detail panel (purpose, explanation, code sample, logic flow).
- **Search** bar to find nodes by name.

## JSON Structure

Each node in `tree.json` follows this shape:

```json
{
  "name": "AuthService",
  "type": "file",
  "path": "src/services/auth.ts",
  "description": "Handles user authentication and session management.",
  "details": "...",
  "purpose": "Manages login, logout, and token refresh flows.",
  "explanation": "Uses JWT tokens stored in httpOnly cookies. On login, validates credentials against the database, generates an access token and refresh token...",
  "language": "typescript",
  "children": [
    {
      "name": "login",
      "type": "function",
      "path": "src/services/auth.ts",
      "line_start": 24,
      "line_end": 45,
      "purpose": "Authenticates a user with email and password.",
      "explanation": "Checks the provided credentials against bcrypt hashes in the users table...",
      "logic_flow": ["Validate email format", "Query user by email", "Compare password hash", "Generate JWT pair", "Set cookie and return user object"],
      "api_calls": ["bcrypt.compare", "jwt.sign", "db.users.findUnique"],
      "dependencies": ["bcrypt", "jsonwebtoken", "prisma"],
      "code_sample": "async function login(email: string, password: string) {\n  const user = await db.users.findUnique({ where: { email } });\n  ...\n}"
    }
  ]
}
```

### Node Types

| Type | Meaning |
|------|---------|
| `repo` | Root node (the repository) |
| `features` | Top-level feature grouping |
| `feature`, `domain`, `service`, `component` | AI-generated architecture levels |
| `code` | Raw file-tree section |
| `folder` | Directory |
| `file` | Source file |
| `function` | Parsed function |
| `class` | Parsed class |

### Fields

| Field | Description |
|-------|-------------|
| `name` | Node display name |
| `type` | One of the types above |
| `path` | Repo-relative POSIX path (e.g. `src/app.ts`) |
| `description` | Short summary |
| `purpose` | What this node does |
| `explanation` | How it works (developer docs style) |
| `details` | Additional context |
| `language` | Programming language (files only) |
| `children` | Array of child nodes |
| `line_start` / `line_end` | Line range (functions/classes) |
| `logic_flow` | Step-by-step internal logic |
| `api_calls` | External functions/endpoints called |
| `dependencies` | Key imports/libraries |
| `code_sample` | Source code snippet |
| `usages` | Files that reference this symbol |

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `OPENAI_API_KEY` | — | Required for AI features |
| `OPENAI_MODEL` | `gpt-5-nano` | Model to use |
| `ENRICH_MAX_FILES` | `999` | Max files to enrich with AI |

Without an API key, the tool still works — you get a file-tree with auto-generated descriptions based on code structure.
