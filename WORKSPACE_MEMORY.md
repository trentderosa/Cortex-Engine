# Workspace Memory

## Overview

Workspaces now act like long-lived project contexts instead of temporary chat buckets.

Each workspace has:
- shared conversation memory across chats
- shared file memory across chats
- a rolling workspace summary
- isolated retrieval scoped to that workspace only

## Storage model

The workspace memory system uses:
- `conversations.workspace_id`
  - links a chat thread to a workspace
- `workspace_memory_items`
  - durable memory records extracted from prior chats and workspace files
  - includes `workspace_id`, `user_id`, `source_conversation_id`, `source_message_id`, `memory_type`, `title`, `content`, `keywords_json`, and `importance`
- the workspace summary is not stored: it is built from the current memory and files each time it is needed
  (a `workspace_memory_summaries` table left in older databases is no longer read)
- `user_knowledge_files.workspace_id`
  - workspace-level note/file storage
- `uploaded_files`
  - still tied to conversations, but workspace uploads are reused by joining through workspace-linked conversations

## Memory ingestion

After each workspace chat turn:
1. the user and assistant messages are stored normally
2. durable workspace memory items are extracted
3. facts about the user stay out of their account memory; only a name they give is saved there

Workspace file uploads also create file-memory entries so future chats can use them.

## Retrieval

When a chat runs inside a workspace, the prompt includes:
1. current chat history
2. workspace summary
3. relevant workspace memory hits
4. relevant workspace files
5. current-chat uploaded files
6. personal user notes

Workspace retrieval uses lexical ranking over:
- `workspace_memory_items`
- workspace knowledge files
- uploaded files from conversations linked to the same workspace

## Changing and deleting

- `PATCH /workspaces/{id}/memory/{item_id}` corrects an item, `DELETE` forgets it. Allowed for the project owner and the member it
  came from. Repeats of the same sentence and the turn summaries that quote it go too, so the next question no longer sees it
- the project panel lists the memory with a button to forget each item
- the chats themselves are not changed: a chat that says it still says it
- deleting a project file, or a chat with attachments, also deletes the excerpts of those files
- other memory outlives the chat it came from

## Isolation rules

- workspace memory is only visible to members of that workspace
- workspace A does not leak into workspace B
- other users do not inherit memory from someone else's workspace
- non-workspace chats do not import all workspace files anymore
- "recent conversation history" only has chats from the same place: the same project, or for a general chat other general chats
- project chats are shared, so what is known about one member (account memory) is never saved with the chat or shown to another

## UX behavior

- selecting a workspace activates shared memory for new chats
- new chats created while a workspace is active inherit that workspace context
- workspace files are visible from the workspace panel
- the workspace summary is shown in the active workspace panel
