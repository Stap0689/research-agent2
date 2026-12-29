# Python API

Use the installed package's types and docstrings, or the [Python API guide](https://github.com/teng-lin/notebooklm-py/blob/main/docs/python-api.md). Don't guess method names. The approval rules in SKILL.md apply here too.

```python
import asyncio

from notebooklm import NotebookLMClient


async def main(url: str) -> None:
    async with NotebookLMClient.from_storage() as client:
        notebook = await client.notebooks.create("Research: topic")
        source = await client.sources.add_url(notebook.id, url)
        await client.sources.wait_until_ready(notebook.id, source.id, timeout=600)

        answer = await client.chat.ask(
            notebook.id, "Summarize the key arguments", source_ids=[source.id]
        )
        print(answer.answer)

        task = await client.artifacts.generate_audio(
            notebook.id,
            source_ids=[source.id],
            instructions="Focus on the key arguments",
        )
        final = await client.artifacts.wait_for_completion(notebook.id, task.task_id, timeout=1200)
        if not final.is_complete:
            raise RuntimeError(f"Generation ended with {final.status}: {final.error}")
        await client.artifacts.download_audio(
            notebook.id, "./podcast.m4a", artifact_id=task.task_id
        )


asyncio.run(main("https://example.com"))
```

- `NotebookLMClient.from_storage()` is an async context manager. Don't await it.
- A client isn't thread-safe. Create one per event loop.
- Namespaces: `notebooks`, `sources`, `chat`, `research`, `artifacts`, `mind_maps`, `notes`, `settings`, `sharing`, `labels`, `collections`.

**Finding the passage behind a citation.** `start_char` and `end_char` are positions in NotebookLM's structured document, not in the text from `source fulltext`. Import `resolve_chat_reference_passage` from `notebooklm` and call `await resolve_chat_reference_passage(client, notebook_id, reference)`.
