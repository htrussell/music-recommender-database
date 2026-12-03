import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import sqlglot

from main import (
    AssistantRequest,
    CatalogCandidateRequest,
    SemanticCatalogRequest,
    CHAT_MODEL,
    EMBEDDING_MODEL,
    MODEL,
    OLLAMA_URL,
    SQL_MODEL,
    TrackIdentity,
    TrackVerificationRequest,
    YouTubePreviewRequest,
    app,
    ai_models,
    assistant_json,
    call_cloudflare_worker,
    call_ollama,
    catalog_candidates,
    clean_json,
    extract_youtube_playlist_id,
    fetch_catalog_for_request,
    find_youtube_preview,
    generate_catalog_query,
    embed_text,
    load_demo_profile,
    load_youtube_playlist,
    list_ollama_models,
    resolve_ollama_url,
    select_request_models,
    semantic_catalog_candidates,
    verify_discovered_tracks,
    validate_read_query,
)


class ReadOnlyQueryValidationTests(unittest.TestCase):
    def test_demo_profile_endpoint_rejects_non_positive_ids(self) -> None:
        with self.assertRaises(HTTPException) as error:
            load_demo_profile(0)

        self.assertEqual(error.exception.status_code, 422)

    def test_demo_profile_endpoint_proxies_profile_and_catalog_matches(self) -> None:
        payload = {
            "profile": {"listener_id": 1, "top_artist": "Alice"},
            "artist_mapping_status": "matched",
            "genre_mapping_status": "matched",
            "matched_genre": {"genre_id": 1, "genre_name": "Jazz"},
            "tracks": [{"catalog_track_id": "t1", "title": "Blue Train"}],
        }
        response = httpx.Response(
            200,
            json=payload,
            request=httpx.Request("GET", "http://duckdb/demo-profiles/1"),
        )
        with patch("main.httpx.get", return_value=response) as duckdb_request:
            result = load_demo_profile(1)

        self.assertEqual(result, payload)
        self.assertEqual(
            duckdb_request.call_args.args[0],
            "http://duckdb:8001/demo-profiles/1",
        )

    def test_demo_profile_endpoint_preserves_unknown_id_response(self) -> None:
        response = httpx.Response(
            404,
            json={"detail": "Demo listener 5000 was not found."},
            request=httpx.Request("GET", "http://duckdb/demo-profiles/5000"),
        )
        with patch("main.httpx.get", return_value=response):
            with self.assertRaises(HTTPException) as error:
                load_demo_profile(5000)

        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(error.exception.detail, "Demo listener 5000 was not found.")

    def test_cloudflare_models_are_assigned_to_the_expected_roles(self) -> None:
        self.assertEqual(MODEL, "gemma")
        self.assertEqual(CHAT_MODEL, "granite")
        self.assertEqual(SQL_MODEL, "granite")
        self.assertEqual(EMBEDDING_MODEL, "nomic-embed-text:v1.5")

    def test_ollama_embed_text_requires_a_768_dimension_vector(self) -> None:
        response = httpx.Response(
            200,
            json={"embeddings": [[0.1] * 768]},
            request=httpx.Request("POST", "http://ollama:11434/api/embed"),
        )
        with patch("main.httpx.post", return_value=response):
            embedding = embed_text("sleep music")

        self.assertEqual(len(embedding), 768)

    def test_semantic_catalog_candidates_hydrate_duckdb_rows(self) -> None:
        cursor = MagicMock()
        cursor.fetchall.return_value = [
            {"catalog_track_id": "t1", "semantic_similarity": 0.91},
            {"catalog_track_id": "t2", "semantic_similarity": 0.82},
        ]
        postgres = MagicMock()
        postgres.__enter__.return_value = postgres
        postgres.cursor.return_value.__enter__.return_value = cursor

        with (
            patch("main.embed_text", return_value=[0.1] * 768),
            patch("main.psycopg2.connect", return_value=postgres),
            patch(
                "main.query_duckdb_catalog",
                return_value=[
                    {"catalog_track_id": "t1", "title": "One"},
                    {"catalog_track_id": "t2", "title": "Two"},
                ],
            ) as duckdb_query,
        ):
            response = semantic_catalog_candidates(SemanticCatalogRequest(
                goal="sleep music",
                exclude_terms=["metal"],
                limit=40,
            ))

        self.assertEqual(response["candidates"][0]["semantic_similarity"], 0.91)
        self.assertEqual(response["candidates"][1]["semantic_similarity"], 0.82)
        duckdb_query.assert_called_once()
        self.assertEqual(
            duckdb_query.call_args.args,
            ("search_track_ids", {"track_ids": ["t1", "t2"], "exclude_terms": ["metal"], "limit": 40}),
        )

    def test_allows_catalog_select_and_adds_row_limit(self) -> None:
        query = validate_read_query("SELECT track_id, track_name FROM tracks")

        self.assertIn("FROM tracks", query)
        self.assertIn("LIMIT 100", query)

    def test_allows_partial_name_matching_for_catalog_queries(self) -> None:
        query = validate_read_query(
            "SELECT tracks.track_id AS catalog_track_id, tracks.track_name AS title "
            "FROM tracks WHERE tracks.track_name ILIKE '%blue%train%' "
            "AND tracks.duration_ms <= 1800000"
        )

        self.assertIn("ILIKE", query)
        self.assertIn("AND", query)

    def test_repairs_invalid_model_sql_before_catalog_execution(self) -> None:
        malformed_query = "SELECT FROM tracks WHERE EXCLUDE 'country, holiday music'"
        with patch(
            "main.call_cloudflare_worker",
            side_effect=[
                {"sql": malformed_query},
                {"sql": "SELECT track_id FROM tracks"},
            ],
        ) as ollama:
            safe_query = generate_catalog_query("Recommend indie music; exclude country.")

        self.assertEqual(safe_query, "SELECT track_id FROM tracks LIMIT 100")
        self.assertEqual(ollama.call_count, 2)
        self.assertEqual(ollama.call_args_list[0].kwargs["model"], SQL_MODEL)
        self.assertEqual(ollama.call_args_list[1].kwargs["model"], SQL_MODEL)
        repair_request = ollama.call_args.args[1]
        self.assertIn(malformed_query, repair_request)
        self.assertIn("validation_error", repair_request)

    def test_repairs_query_that_does_not_read_from_catalog(self) -> None:
        with patch(
            "main.call_cloudflare_worker",
            side_effect=[
                {"sql": "SELECT 'indie and alternative'"},
                {"sql": "SELECT tracks.track_id, tracks.track_name FROM tracks"},
            ],
        ) as ollama:
            safe_query = generate_catalog_query(
                "Find new indie and alternative music with atmospheric guitars and thoughtful lyrics."
            )

        self.assertEqual(
            safe_query,
            "SELECT tracks.track_id, tracks.track_name FROM tracks LIMIT 100",
        )
        repair_instruction = ollama.call_args.args[0]
        self.assertIn("omitted its FROM clause", repair_instruction)
        self.assertIn("FROM tracks", repair_instruction)

    def test_completes_model_catalog_projection_missing_from_clause(self) -> None:
        projection = (
            "SELECT tracks.track_id AS catalog_track_id, tracks.track_name AS title, "
            "artists.artist_name AS artist, tracks.duration_ms, genre.genre_name AS genre, "
            "track_feel.energy AS energy"
        )
        with patch("main.call_cloudflare_worker", return_value={"sql": projection}) as ollama:
            safe_query = generate_catalog_query("Recommend indie music with atmospheric guitars.")

        self.assertIn("FROM tracks", safe_query)
        self.assertIn("LEFT JOIN artists", safe_query)
        self.assertIn("LEFT JOIN genre", safe_query)
        self.assertIn("LEFT JOIN track_feel", safe_query)
        self.assertIn("LIMIT 100", safe_query)
        ollama.assert_called_once()

    def test_replaces_invalid_direct_artist_join_with_catalog_relationship(self) -> None:
        generated_query = (
            "SELECT tracks.track_id AS catalog_track_id, tracks.track_name AS title, "
            "artists.artist_name AS artist FROM tracks "
            "JOIN artists ON tracks.artist_id = artists.artist_id"
        )
        with patch("main.call_cloudflare_worker", return_value={"sql": generated_query}):
            safe_query = generate_catalog_query("Recommend indie tracks.")

        self.assertIn(
            "LEFT JOIN track_artists ON tracks.track_id = track_artists.track_id",
            safe_query,
        )
        self.assertIn(
            "LEFT JOIN artists ON track_artists.artist_id = artists.artist_id",
            safe_query,
        )
        self.assertNotIn("tracks.artist_id", safe_query)

    def test_qualifies_unambiguous_catalog_columns_before_joining(self) -> None:
        generated_query = (
            "SELECT tracks.track_id AS catalog_track_id, tracks.track_name AS title, "
            "genre_name AS genre FROM tracks"
        )
        with patch("main.call_cloudflare_worker", return_value={"sql": generated_query}):
            safe_query = generate_catalog_query("Recommend indie tracks.")

        self.assertIn("genre.genre_name AS genre", safe_query)
        self.assertIn(
            "LEFT JOIN genre ON tracks.genre_id = genre.genre_id",
            safe_query,
        )

    def test_rebuilds_invalid_model_from_source_from_catalog_projection(self) -> None:
        generated_query = (
            "SELECT tracks.track_id AS catalog_track_id, tracks.track_name AS title, "
            "artists.artist_name AS artist FROM track_id"
        )
        with patch("main.call_cloudflare_worker", return_value={"sql": generated_query}) as ollama:
            safe_query = generate_catalog_query("Recommend indie tracks.")

        self.assertIn("FROM tracks", safe_query)
        self.assertIn(
            "LEFT JOIN track_artists ON tracks.track_id = track_artists.track_id",
            safe_query,
        )
        self.assertIn(
            "LEFT JOIN artists ON track_artists.artist_id = artists.artist_id",
            safe_query,
        )
        ollama.assert_called_once()

    def test_rejects_columns_not_present_in_catalog_schema(self) -> None:
        with self.assertRaises(HTTPException) as error:
            validate_read_query(
                "SELECT artist_genres.artist_country FROM artist_genres"
            )

        self.assertIn("not available", error.exception.detail)

    def test_rejects_query_if_model_correction_is_still_invalid(self) -> None:
        with (
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"sql": "SELECT track_id FROM secret_table"},
                    {"sql": "DELETE FROM tracks"},
                ],
            ),
            self.assertRaises(HTTPException) as error,
        ):
            generate_catalog_query("Recommend some music.")

        self.assertEqual(error.exception.status_code, 502)

    def test_caps_large_limits(self) -> None:
        query = validate_read_query("SELECT track_name FROM tracks LIMIT 5000")
        parsed = sqlglot.parse_one(query, read="postgres")

        self.assertEqual(parsed.args["limit"].expression.this, "100")

    def test_rejects_data_modification(self) -> None:
        with self.assertRaises(HTTPException):
            validate_read_query("DELETE FROM tracks")

    def test_rejects_multiple_statements(self) -> None:
        with self.assertRaises(HTTPException):
            validate_read_query("SELECT track_id FROM tracks; DROP TABLE tracks")

    def test_rejects_non_music_tables(self) -> None:
        with self.assertRaises(HTTPException):
            validate_read_query("SELECT * FROM information_schema.tables")

    def test_rejects_unsafe_functions(self) -> None:
        with self.assertRaises(HTTPException):
            validate_read_query("SELECT pg_sleep(10) FROM tracks")

    def test_rejects_non_numeric_limits(self) -> None:
        with self.assertRaises(HTTPException):
            validate_read_query("SELECT track_id FROM tracks LIMIT ALL")

    def test_assistant_uses_catalog_rows_before_final_response(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return JSON with a "reply" field.',
            userContent="Recommend energetic rock tracks.",
        )
        with (
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"tool": "search_tracks", "arguments": {"genre": "rock"}},
                    {"reply": "Try these tracks."},
                ],
            ) as ollama,
            patch(
                "main.query_duckdb_catalog",
                return_value=[
                    {
                        "catalog_track_id": 42,
                        "title": "Example",
                        "artist": "Example artist",
                        "duration_ms": 180000,
                        "energy": 0.8,
                    }
                ],
            ) as query,
        ):
            response = assistant_json(request)

        self.assertEqual(response["result"], {"reply": "Try these tracks."})
        self.assertEqual(response["catalog"][0]["catalog_track_id"], 42)
        self.assertEqual(response["catalog_source"], "duckdb")
        query.assert_called_once_with("search_tracks", {"genre": "rock"})
        self.assertIn('"catalog_track_id": 42', ollama.call_args_list[1].args[1])
        self.assertIn("db:<catalog_track_id>", ollama.call_args_list[1].args[0])
        self.assertIn("search_tracks", ollama.call_args_list[0].args[0])
        self.assertEqual(ollama.call_args_list[0].kwargs["model"], SQL_MODEL)
        self.assertEqual(ollama.call_args_list[0].kwargs["max_tokens"], 384)
        self.assertEqual(ollama.call_args_list[1].kwargs["model"], MODEL)
        self.assertEqual(ollama.call_args_list[1].kwargs["max_tokens"], 512)

    def test_assistant_skips_catalog_query_for_small_talk(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return JSON with a "reply" field.',
            userContent='CONVERSATION HISTORY:\nNo previous messages.\n\nNEW LISTENER MESSAGE:\n"hi"',
            task="chat",
        )
        with (
            patch("main.call_cloudflare_worker", return_value={"reply": "Hello!"}) as ollama,
            patch("main.query_music_catalog") as query,
            patch("main.query_duckdb_catalog") as duckdb_query,
        ):
            response = assistant_json(request)

        self.assertEqual(
            response,
            {"result": {"reply": "Hello!"}, "catalog": [], "catalog_source": "none", "model": CHAT_MODEL},
        )
        query.assert_not_called()
        duckdb_query.assert_not_called()
        ollama.assert_called_once()
        self.assertEqual(ollama.call_args.kwargs["model"], CHAT_MODEL)
        self.assertEqual(ollama.call_args.kwargs["max_tokens"], 512)
        self.assertNotIn("MUSIC CATALOG", ollama.call_args.args[1])

    def test_uses_postgres_when_tool_plan_requests_fallback(self) -> None:
        with (
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"tool": "postgres_fallback", "arguments": {"reason": "Needs a country filter."}},
                    {"sql": "SELECT track_name FROM tracks"},
                    {"reply": "Here are the results."},
                ],
            ),
            patch("main.query_music_catalog", return_value=[{"title": "Example"}]) as query,
            patch("main.query_duckdb_catalog") as duckdb_query,
        ):
            result = assistant_json(
                AssistantRequest(
                    systemInstruction="Return a JSON reply.",
                    userContent="Find songs by artists from a certain country.",
                )
            )

        self.assertEqual(result["catalog_source"], "postgres")
        query.assert_called_once_with("SELECT tracks.track_name FROM tracks LIMIT 100")
        duckdb_query.assert_not_called()

    def test_falls_back_to_postgres_if_duckdb_is_unavailable(self) -> None:
        with (
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"tool": "search_tracks", "arguments": {"query": "blue train"}},
                    {"sql": "SELECT track_name FROM tracks"},
                    {"reply": "Here are the results."},
                ],
            ),
            patch(
                "main.query_duckdb_catalog",
                side_effect=HTTPException(status_code=503, detail="DuckDB is unavailable."),
            ),
            patch("main.query_music_catalog", return_value=[{"title": "Blue Train"}]) as query,
        ):
            result = assistant_json(
                AssistantRequest(
                    systemInstruction="Return a JSON reply.",
                    userContent="Find Blue Train.",
                )
            )

        self.assertEqual(result["catalog_source"], "postgres")
        query.assert_called_once_with("SELECT tracks.track_name FROM tracks LIMIT 100")

    def test_falls_back_to_postgres_when_duckdb_rejects_model_arguments(self) -> None:
        with (
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"tool": "search_tracks", "arguments": {"query": "blue train"}},
                    {"sql": "SELECT track_name FROM tracks"},
                    {"reply": "Here are the results."},
                ],
            ),
            patch(
                "main.query_duckdb_catalog",
                side_effect=HTTPException(
                    status_code=422,
                    detail="DuckDB rejected the catalog-tool arguments: invalid limit.",
                ),
            ),
            patch("main.query_music_catalog", return_value=[{"title": "Blue Train"}]) as query,
        ):
            result = assistant_json(
                AssistantRequest(
                    systemInstruction="Return a JSON reply.",
                    userContent="Find Blue Train.",
                )
            )

        self.assertEqual(result["catalog_source"], "postgres")
        query.assert_called_once_with("SELECT tracks.track_name FROM tracks LIMIT 100")

    def test_empty_duckdb_results_do_not_trigger_unnecessary_postgres_fallback(self) -> None:
        with (
            patch(
                "main.generate_catalog_tool",
                return_value={"tool": "search_tracks", "arguments": {"query": "missing song"}},
            ),
            patch("main.query_duckdb_catalog", return_value=[]) as duckdb_query,
            patch("main.query_music_catalog") as postgres_query,
        ):
            rows, source = fetch_catalog_for_request("Find a missing song.")

        self.assertEqual(rows, [])
        self.assertEqual(source, "duckdb")
        duckdb_query.assert_called_once()
        postgres_query.assert_not_called()

    def test_skips_database_for_requests_that_need_no_catalog_facts(self) -> None:
        with (
            patch(
                "main.generate_catalog_tool",
                return_value={"tool": "no_catalog", "arguments": {}},
            ),
            patch("main.query_duckdb_catalog") as duckdb_query,
            patch("main.query_music_catalog") as postgres_query,
        ):
            rows, source = fetch_catalog_for_request("I like upbeat music.")

        self.assertEqual((rows, source), ([], "none"))
        duckdb_query.assert_not_called()
        postgres_query.assert_not_called()

    def test_artist_question_uses_artist_catalog_tool_and_supplies_facts(self) -> None:
        question = 'NEW LISTENER MESSAGE:\n"Is Alice a jazz artist?"'
        rows = [{"artist_id": 1, "artist_name": "Alice", "artist_country": "US", "catalog_tags": "Jazz"}]
        with (
            patch("main.call_sql_worker", return_value={"tool": "search_artists", "arguments": {"query": "Alice"}}) as planner,
            patch("main.query_duckdb_catalog", return_value=rows) as query,
            patch("main.call_cloudflare_worker", return_value={"reply": "The catalog lists Alice under Jazz."}) as model,
        ):
            response = assistant_json(AssistantRequest(systemInstruction="Answer the question.", userContent=question, task="chat"))

        self.assertEqual(response["catalog"], rows)
        query.assert_called_once_with("search_artists", {"query": "Alice"})
        self.assertIn("search_artists", planner.call_args.args[0])
        self.assertIn('"artist_name": "Alice"', model.call_args.args[1])
        self.assertIn("independent of listener profiles", model.call_args.args[0])

    def test_chat_without_catalog_evidence_is_told_not_to_guess(self) -> None:
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch("main.call_cloudflare_worker", return_value={"reply": "I cannot verify that."}) as model,
        ):
            assistant_json(AssistantRequest(systemInstruction="Answer the question.", userContent="Does this artist play guitar?", task="chat"))

        self.assertIn("No catalog search results were supplied", model.call_args.args[1])
        self.assertIn("cannot verify the claim rather than guessing", model.call_args.args[0])

    def test_active_queue_context_remains_available_without_catalog_results(self) -> None:
        queue_context = (
            'ACTIVE QUEUE ITEMS (authoritative): '
            '[{"title":"Stardust","artist":"Halsey","duration":3,"reason":"Matches the goal."}]'
        )
        with (
            patch(
                "main.generate_catalog_tool",
                return_value={"tool": "no_catalog", "arguments": {}},
            ),
            patch("main.call_cloudflare_worker", return_value={"reply": "Stardust by Halsey matches your goal."}) as ollama,
        ):
            response = assistant_json(
                AssistantRequest(
                    systemInstruction="You are the taste concierge.",
                    userContent=f"{queue_context}\nNEW LISTENER MESSAGE:\nTell me about the songs you recommended.",
                )
            )

        self.assertIn("Stardust", ollama.call_args.args[1])
        self.assertIn("must never be used to deny knowledge", ollama.call_args.args[0])
        self.assertEqual(response["catalog"], [])
        self.assertEqual(response["catalog_source"], "none")

    def test_playback_state_takes_precedence_over_queue_order(self) -> None:
        playback_context = (
            'CURRENT PLAYBACK STATE (authoritative): '
            '{"status":"playing","title":"Second Song","artist":"Artist B"}'
        )
        queue_context = (
            'ACTIVE QUEUE ITEMS (authoritative): '
            '[{"title":"First Song","artist":"Artist A"},{"title":"Second Song","artist":"Artist B"}]'
        )
        with (
            patch("main.generate_catalog_tool", return_value={"tool": "no_catalog", "arguments": {}}),
            patch("main.call_cloudflare_worker", return_value={"reply": "Second Song by Artist B is playing."}) as model,
        ):
            assistant_json(
                AssistantRequest(
                    systemInstruction="You are the taste concierge.",
                    userContent=(
                        f"{playback_context}\n{queue_context}\n"
                        "NEW LISTENER MESSAGE:\nWhat song is currently playing?"
                    ),
                    task="chat",
                )
            )

        self.assertIn("Second Song", model.call_args.args[1])
        self.assertIn("do not substitute the first or next ACTIVE QUEUE ITEMS song", model.call_args.args[0])

    def test_similar_song_chat_uses_the_generated_candidate_pool(self) -> None:
        user_content = (
            'SIMILARITY REFERENCE TRACKS: [{"title":"Reference Song","artist":"Artist A"}]\n'
            'GENERATED CANDIDATE POOL: [{"id":"db:2","title":"Different Song","artist":"Artist B"}]\n'
            'ACTIVE QUEUE ITEMS: [{"title":"Queued Song","artist":"Artist C"}]\n'
            "NEW LISTENER MESSAGE: Find similar songs."
        )
        with (
            patch("main.generate_catalog_tool", return_value={"tool": "no_catalog", "arguments": {}}),
            patch("main.call_cloudflare_worker", return_value={"reply": "Different Song by Artist B."}) as model,
        ):
            assistant_json(
                AssistantRequest(
                    systemInstruction="You are the taste concierge.",
                    userContent=user_content,
                    task="chat",
                )
            )

        self.assertIn("choose only from GENERATED CANDIDATE POOL", model.call_args.args[0])
        self.assertIn("Do not recommend SIMILARITY REFERENCE TRACKS or ACTIVE QUEUE ITEMS", model.call_args.args[0])

    def test_chat_queue_additions_require_catalog_ids_and_confirmation(self) -> None:
        with (
            patch("main.generate_catalog_tool", return_value={"tool": "no_catalog", "arguments": {}}),
            patch("main.call_cloudflare_worker", return_value={"reply": "I can suggest songs, but cannot add them from chat."}) as model,
        ):
            assistant_json(
                AssistantRequest(
                    systemInstruction="You are the taste concierge.",
                    userContent="Recommend some songs and add them to my queue.",
                    task="chat",
                )
            )

        self.assertIn("suggested_queue_additions only with exact content_id values", model.call_args.args[0])
        self.assertIn("must click the displayed add button", model.call_args.args[0])
        self.assertIn("avoid tracks listed in CHAT RECOMMENDATION HISTORY", model.call_args.args[0])
        self.assertIn("add recommendations from the immediately preceding assistant turn", model.call_args.args[0])
        self.assertIn("recommended_track_ids", model.call_args.args[0])

    def test_cloudflare_worker_receives_model_and_chat_messages(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {"result": '{"reply":"Hello!"}'}
            result = call_cloudflare_worker("Return JSON.", "Say hello.")

        self.assertEqual(result, {"reply": "Hello!"})
        self.assertEqual(worker.call_args.kwargs["json"]["model"], MODEL)
        self.assertEqual(
            worker.call_args.kwargs["json"]["messages"],
            [
                {"role": "system", "content": "Return JSON."},
                {"role": "user", "content": "Say hello."},
            ],
        )
        self.assertEqual(worker.call_args.kwargs["json"]["max_tokens"], 1024)
        self.assertIn("music-rec-ai.htrussell.workers.dev", worker.call_args.args[0])

    def test_clean_json_extracts_object_from_surrounding_prose(self) -> None:
        result = clean_json(
            'Here is the response you requested:\n```json\n{"reply":"Hello!"}\n```\n'
        )

        self.assertEqual(result, {"reply": "Hello!"})

    def test_clean_json_explains_non_json_response(self) -> None:
        with self.assertRaises(HTTPException) as error:
            clean_json("I cannot provide a JSON response.")

        self.assertEqual(error.exception.status_code, 502)
        self.assertIn("did not return a JSON object", error.exception.detail)

    def test_clean_json_does_not_return_nested_object_from_malformed_response(self) -> None:
        content = (
            '{"reply":"Try "a song".", "extracted_taste_insights":[], '
            '"suggested_recommender_action":{"goal":"Focus","budget":30}}'
        )
        with self.assertRaises(HTTPException):
            clean_json(content)

        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {"result": content}
            result = call_cloudflare_worker("Return JSON.", "Say hello.", allow_plain_text=True)
        self.assertEqual(result["reply"], content)

    def test_cloudflare_chat_model_receives_messages(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {"result": '{"reply":"Hello!"}'}
            result = call_cloudflare_worker(
                "Return JSON.",
                "Say hello.",
                model=CHAT_MODEL,
            )

        self.assertEqual(result, {"reply": "Hello!"})
        self.assertEqual(
            worker.call_args.kwargs["json"],
            {
                "model": CHAT_MODEL,
                "max_tokens": 1024,
                "messages": [
                    {"role": "system", "content": "Return JSON."},
                    {"role": "user", "content": "Say hello."},
                ],
            },
        )

    def test_discovery_task_skips_catalog_planning_and_uses_discovery_token_limit(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return JSON with a "tracks" array.',
            userContent='Goal: "ambient music for reading"; Target Duration: 30 minutes',
            task="discovery",
        )
        with (
            patch("main.call_cloudflare_worker", return_value={"tracks": []}) as worker,
            patch("main.fetch_catalog_for_request") as catalog,
        ):
            response = assistant_json(request)

        self.assertEqual(response["result"], {"tracks": []})
        self.assertEqual(response["catalog"], [])
        self.assertEqual(response["catalog_source"], "none")
        catalog.assert_not_called()
        worker.assert_called_once()
        self.assertEqual(worker.call_args.kwargs["model"], MODEL)
        self.assertEqual(worker.call_args.kwargs["max_tokens"], 1400)

    def test_playlist_recommendation_skips_redundant_catalog_planning(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return JSON with a "recommendations" array.',
            userContent="CANDIDATE POOL (Compact Format):\nID: playlist:1 | Sample - Artist",
            task="recommendation",
            skipCatalog=True,
        )
        with (
            patch("main.fetch_catalog_for_request") as catalog,
            patch(
                "main.call_cloudflare_worker",
                return_value={"recommendations": []},
            ) as worker,
        ):
            response = assistant_json(request)

        self.assertEqual(response["result"], {"recommendations": []})
        self.assertEqual(response["catalog"], [])
        self.assertEqual(response["catalog_source"], "none")
        catalog.assert_not_called()
        worker.assert_called_once()
        self.assertEqual(worker.call_args.kwargs["model"], MODEL)

    def test_discovered_track_verification_rejects_wrong_artist_for_exact_title(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": 17,
                    "title": "Harvey",
                    "artist": "Alex G",
                    "duration_ms": 210000,
                    "genre": "Indie",
                    "candidate_artist_match": 0,
                    "title_similarity": 1.0,
                    "artist_similarity": 0.2,
                }
            ],
        ) as query:
            result = verify_discovered_tracks(
                TrackVerificationRequest(tracks=[TrackIdentity(title="Harvey", artist="Tyler, The Creator")])
            )

        self.assertEqual(result["tracks"], [])
        query.assert_called_once()

    def test_discovered_track_verification_rejects_ambiguous_title_without_artist_match(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {"candidate_index": 0, "catalog_track_id": 1, "title": "Young", "artist": "Artist A", "candidate_artist_match": 0, "title_similarity": 1.0, "artist_similarity": 0.2, "popularity": 20},
                {"candidate_index": 0, "catalog_track_id": 2, "title": "Young", "artist": "Artist B", "candidate_artist_match": 0, "title_similarity": 1.0, "artist_similarity": 0.4, "popularity": 10},
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(tracks=[TrackIdentity(title="Young", artist="Unknown Artist")])
            )

        self.assertEqual(result["tracks"], [])

    def test_discovered_track_verification_uses_exact_musicbrainz_artist(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "local-1",
                    "title": "Blue Train",
                    "artist": "Other Artist",
                    "candidate_artist_match": 0,
                    "source": "primary",
                },
                {
                    "candidate_index": 0,
                    "catalog_track_id": "mb:recording-1",
                    "title": "Blue Train",
                    "artist": "John Coltrane",
                    "duration_ms": 640000,
                    "candidate_artist_match": 1,
                    "source": "musicbrainz",
                },
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Blue Train", artist="John Coltrane")]
                )
            )

        self.assertEqual(len(result["tracks"]), 1)
        self.assertEqual(result["tracks"][0]["catalog_track_id"], "mb:recording-1")
        self.assertFalse(result["tracks"][0]["artist_corrected"])
        self.assertEqual(result["tracks"][0]["source"], "musicbrainz")

    def test_discovered_track_verification_accepts_close_title_and_artist_matches(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "Blue Train",
                    "artist": "Alice",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.94,
                    "artist_similarity": 0.96,
                    "source": "primary",
                }
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Blue Trane", artist="Alyce")]
                )
            )

        self.assertEqual(len(result["tracks"]), 1)
        self.assertEqual(result["tracks"][0]["catalog_track_id"], "track-1")
        self.assertTrue(result["tracks"][0]["artist_corrected"])

    def test_discovered_track_verification_does_not_prefer_wrong_artist_exact_title(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {"candidate_index": 0, "catalog_track_id": "cover", "title": "Blue Train",
                 "artist": "Other Artist", "candidate_artist_match": 0,
                 "title_similarity": 1.0, "artist_similarity": 0.3},
                {"candidate_index": 0, "catalog_track_id": "original", "title": "Blue Train - Remastered",
                 "artist": "Alice", "candidate_artist_match": 1,
                 "title_similarity": 0.85, "artist_similarity": 1.0},
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(tracks=[TrackIdentity(title="Blue Train", artist="Alice")])
            )

        self.assertEqual([track["catalog_track_id"] for track in result["tracks"]], ["original"])

    def test_discovered_track_verification_rejects_strong_title_with_wrong_artist(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "Blue Train",
                    "artist": "Alice",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.94,
                    "artist_similarity": 0.12,
                    "source": "primary",
                }
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Blue Trane", artist="Unknown Artist")]
                )
            )

        self.assertEqual(result["tracks"], [])

    def test_discovered_track_verification_rejects_weak_title_and_artist_match(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "A Different Song",
                    "artist": "Another Artist",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.66,
                    "artist_similarity": 0.2,
                }
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Requested Song", artist="Requested Artist")]
                )
            )

        self.assertEqual(result["tracks"], [])

    def test_discovered_track_verification_selects_best_ambiguous_fuzzy_candidate(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "Blue Train",
                    "artist": "Alice",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.94,
                    "artist_similarity": 0.94,
                },
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-2",
                    "title": "Blue Trane",
                    "artist": "Alyce",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.95,
                    "artist_similarity": 0.95,
                },
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Blue Trains", artist="Alycee")]
                )
            )

        self.assertEqual(len(result["tracks"]), 1)
        self.assertEqual(result["tracks"][0]["catalog_track_id"], "track-2")

    def test_discovered_track_verification_rejects_loose_title_match_with_wrong_artist(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "Blue Train",
                    "artist": "Alice",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.83,
                    "artist_similarity": 0.12,
                }
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Blue Trains", artist="Unknown Artist")]
                )
            )

        self.assertEqual(result["tracks"], [])

    def test_discovered_track_verification_requires_high_artist_similarity(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "Blue Train",
                    "artist": "Alice",
                    "candidate_artist_match": 0,
                    "title_similarity": 0.94,
                    "artist_similarity": 0.84,
                }
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="Blue Trane", artist="Alyce")]
                )
            )

        self.assertEqual(result["tracks"], [])

    def test_discovered_track_verification_rejects_low_title_similarity_with_exact_artist(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[
                {
                    "candidate_index": 0,
                    "catalog_track_id": "track-1",
                    "title": "Blue Train",
                    "artist": "Alice",
                    "candidate_artist_match": 1,
                    "title_similarity": 0.64,
                    "artist_similarity": 1.0,
                }
            ],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(
                    tracks=[TrackIdentity(title="B Trin", artist="Alice")]
                )
            )

        self.assertEqual(result["tracks"], [])

    def test_discovered_track_verification_rejects_unrelated_short_title(self) -> None:
        with patch(
            "main.query_duckdb_catalog",
            return_value=[{
                "candidate_index": 0,
                "catalog_track_id": "wrong",
                "title": "Die Hard",
                "artist": "Kendrick Lamar",
                "candidate_artist_match": 1,
                "title_similarity": 0.75,
            }],
        ):
            result = verify_discovered_tracks(
                TrackVerificationRequest(tracks=[TrackIdentity(title="DNA.", artist="Kendrick Lamar")])
            )

        self.assertEqual(result["tracks"], [])

    def test_catalog_candidates_interleaves_goal_searches_and_requests_fallback(self) -> None:
        rows = [
            [{"catalog_track_id": "indie1"}, {"catalog_track_id": "shared"}],
            [{"catalog_track_id": "alt1"}, {"catalog_track_id": "shared"}],
            [{"catalog_track_id": "fallback"}],
        ]
        with patch("main.query_duckdb_catalog", side_effect=rows) as query:
            response = catalog_candidates(CatalogCandidateRequest(
                goal="Find new indie and alternative music", exclude_terms=["country"]
            ))

        self.assertEqual(
            [row["catalog_track_id"] for row in response["goal_candidates"]],
            ["indie1", "alt1", "shared"],
        )
        self.assertEqual(response["fallback_candidates"][0]["catalog_track_id"], "fallback")
        self.assertIsNone(response["next_offset"])
        self.assertEqual(query.call_args_list[0].args[1]["query"], "indie")
        self.assertEqual(query.call_args_list[1].args[1]["query"], "alternative")
        self.assertEqual(query.call_args_list[2].args[1]["exclude_terms"], ["country"])

    def test_catalog_candidate_next_page_skips_goal_searches(self) -> None:
        page = [{"catalog_track_id": str(index)} for index in range(100)]
        with patch("main.query_duckdb_catalog", return_value=page) as query:
            response = catalog_candidates(CatalogCandidateRequest(goal="indie music", offset=100))

        self.assertEqual(response["goal_candidates"], [])
        self.assertEqual(response["next_offset"], 200)
        query.assert_called_once_with(
            "search_tracks", {"limit": 100, "exclude_terms": [], "offset": 100}
        )

    def test_catalog_candidates_prioritize_genre_and_artist_over_incidental_title_words(self) -> None:
        rows = [
            [{"catalog_track_id": "lyrics", "title": "Clean Lyrics", "artist": "Other", "genre": "pop"}],
            [{"catalog_track_id": "indie", "title": "Horizon", "artist": "Band", "genre": "indie"}],
            [],
        ]
        with patch("main.query_duckdb_catalog", side_effect=rows):
            response = catalog_candidates(CatalogCandidateRequest(goal="music with lyrics and indie"))

        self.assertEqual(
            [row["catalog_track_id"] for row in response["goal_candidates"]],
            ["indie", "lyrics"],
        )

    def test_chat_retries_with_recommendation_model_when_completion_is_empty(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return a conversational JSON reply.",
            userContent="What kind of music might fit my goal?",
            task="chat",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    HTTPException(
                        status_code=502,
                        detail="Cloudflare AI Worker returned a completion without message content.",
                    ),
                    {
                        "reply": "Let’s explore a few styles that fit your goal.",
                        "extracted_taste_insights": [],
                        "suggested_recommender_action": None,
                    },
                ],
            ) as worker,
        ):
            response = assistant_json(request)

        self.assertIn("explore", response["result"]["reply"])
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(worker.call_args_list[0].kwargs["model"], CHAT_MODEL)
        self.assertEqual(worker.call_args_list[1].kwargs["model"], "gemma")
        self.assertEqual(response["model"], "gemma")

    def test_chat_granite_can_request_a_gemma_second_opinion(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return chat JSON with a "consult_gemma" routing field.',
            userContent="The listener says the conversation is not helping.",
            task="chat",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"reply": "I am not sure I understood.", "consult_gemma": True},
                    {"reply": "Let me try a clearer approach.", "consult_gemma": False},
                ],
            ) as worker,
        ):
            response = assistant_json(request)

        self.assertEqual(worker.call_count, 2)
        self.assertEqual(worker.call_args_list[0].kwargs["model"], "granite")
        self.assertIn("genuinely very uncertain", worker.call_args_list[0].args[0])
        self.assertEqual(worker.call_args_list[1].kwargs["model"], "gemma")
        self.assertIn("GRANITE FIRST RESPONSE FOR REVIEW", worker.call_args_list[1].args[1])
        self.assertIn("second opinion", worker.call_args_list[1].args[0])
        self.assertEqual(response["result"], {"reply": "Let me try a clearer approach."})
        self.assertEqual(response["model"], "gemma")

    def test_chat_does_not_escalate_when_granite_does_not_request_it(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return a conversational JSON reply.",
            userContent=(
                "CONVERSATION HISTORY:\n"
                "Listener: Hey, those are just the same things you said before.\n"
                'NEW LISTENER MESSAGE:\n"Thanks for the recommendation."'
            ),
            task="chat",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                return_value={"reply": "You're welcome."},
            ) as worker,
        ):
            response = assistant_json(request)

        worker.assert_called_once()
        self.assertEqual(worker.call_args.kwargs["model"], "granite")
        self.assertEqual(response["model"], "granite")

    def test_chat_repetition_callout_forces_a_gemma_second_opinion(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return a conversational JSON reply.",
            userContent=(
                "CONVERSATION HISTORY:\n"
                "Listener: Can you find songs like the one playing now?\n"
                "Concierge: Here are the same suggestions again.\n"
                'NEW LISTENER MESSAGE:\n"Hey those are just the same things you said before."'
            ),
            task="chat",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    {"reply": "Here are those suggestions again."},
                    {"reply": "You're right. Let me give you a fresh set."},
                ],
            ) as worker,
        ):
            response = assistant_json(request)

        self.assertEqual(worker.call_count, 2)
        self.assertEqual(worker.call_args_list[0].kwargs["model"], "granite")
        self.assertEqual(worker.call_args_list[1].kwargs["model"], "gemma")
        self.assertIn("do not repeat the offending titles", worker.call_args_list[1].args[0])
        self.assertEqual(response["result"]["reply"], "You're right. Let me give you a fresh set.")
        self.assertEqual(response["model"], "gemma")

    def test_recommendation_retries_with_chat_model_when_completion_is_empty(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return playlist recommendations as JSON.",
            userContent="Recommend songs for a calm evening.",
            task="recommendation",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                side_effect=[
                    HTTPException(
                        status_code=502,
                        detail="Cloudflare AI Worker returned a completion without message content.",
                    ),
                    {"recommendations": []},
                ],
            ) as worker,
        ):
            response = assistant_json(request)

        self.assertEqual(response["result"], {"recommendations": []})
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(worker.call_args_list[0].kwargs["model"], MODEL)
        self.assertEqual(worker.call_args_list[1].kwargs["model"], "granite")
        self.assertEqual(worker.call_args_list[1].kwargs["max_tokens"], 512)
        self.assertFalse(worker.call_args_list[1].kwargs["allow_plain_text"])

    def test_recommendation_retries_with_strict_json_instruction_on_invalid_json(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return playlist recommendations as JSON with a "recommendations" array.',
            userContent="Recommend songs for a calm evening.",
            task="recommendation",
        )
        invalid_json = HTTPException(
            status_code=502,
            detail="AI provider did not return a JSON object. Response began: 'Here are some songs'",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                side_effect=[invalid_json, {"recommendations": []}],
            ) as worker,
        ):
            response = assistant_json(request)

        self.assertEqual(response["result"], {"recommendations": []})
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(worker.call_args_list[0].kwargs["model"], MODEL)
        self.assertEqual(worker.call_args_list[1].kwargs["model"], "granite")
        self.assertIn("previous model did not return a valid JSON object", worker.call_args_list[1].args[0])

    def test_empty_completions_from_every_worker_model_return_clear_error(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return playlist recommendations as JSON.",
            userContent="Recommend songs for a calm evening.",
            task="recommendation",
        )
        empty_completion = HTTPException(
            status_code=502,
            detail="Cloudflare AI Worker returned a completion without message content.",
        )
        with (
            patch("main.fetch_catalog_for_request", return_value=([], "none")),
            patch(
                "main.call_cloudflare_worker",
                side_effect=[empty_completion, empty_completion],
            ) as worker,
        ):
            with self.assertRaises(HTTPException) as error:
                assistant_json(request)

        self.assertIn("all tried models: gemma, granite", error.exception.detail)
        self.assertEqual(
            [call.kwargs["model"] for call in worker.call_args_list],
            [MODEL, "granite"],
        )

    def test_cloudflare_worker_accepts_object_result(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {"result": {"reply": "Hello!"}}
            result = call_cloudflare_worker("Return JSON.", "Say hello.")

        self.assertEqual(result, {"reply": "Hello!"})

    def test_cloudflare_worker_parses_ai_response_field(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {
                "result": {"response": '{"reply":"Hello!"}'}
            }
            result = call_cloudflare_worker(
                "Return JSON.",
                "Say hello.",
                model=CHAT_MODEL,
            )

        self.assertEqual(result, {"reply": "Hello!"})

    def test_cloudflare_worker_parses_chat_completion_result(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {
                "result": {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": '```json\n{"reply":"Hello!"}\n```',
                            }
                        }
                    ]
                }
            }
            result = call_cloudflare_worker(
                "Return JSON.",
                "Say hello.",
                model=CHAT_MODEL,
            )

        self.assertEqual(result, {"reply": "Hello!"})

    def test_cloudflare_chat_allows_plain_text_as_reply(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {
                "result": {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Hello! How can I assist you today?",
                            }
                        }
                    ]
                }
            }
            result = call_cloudflare_worker(
                "Return a JSON response.",
                "Say hello.",
                model=CHAT_MODEL,
                allow_plain_text=True,
            )

        self.assertEqual(
            result,
            {
                "reply": "Hello! How can I assist you today?",
                "extracted_taste_insights": [],
                "suggested_recommender_action": None,
            },
        )

    def test_cloudflare_chat_surfaces_empty_completion_for_model_fallback(self) -> None:
        with patch("main.httpx.post") as worker:
            worker.return_value.json.return_value = {
                "result": {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "reasoning": "Internal reasoning is not a user-facing reply.",
                            }
                        }
                    ]
                }
            }
            with self.assertRaises(HTTPException) as error:
                call_cloudflare_worker(
                    "Return a JSON response.",
                    "Say hello.",
                    model=CHAT_MODEL,
                    allow_plain_text=True,
                )

        self.assertEqual(error.exception.status_code, 502)
        self.assertIn("without message content", error.exception.detail)

    def test_cloudflare_worker_surfaces_provider_error_details(self) -> None:
        response = httpx.Response(
            500,
            json={
                "error": "Internal Server Error",
                "details": "Expected property name or '}' in JSON at position 7",
            },
            request=httpx.Request("POST", "https://worker.example"),
        )
        with patch("main.httpx.post", return_value=response):
            with self.assertRaises(HTTPException) as error:
                call_cloudflare_worker("Return JSON.", "Say hello.")

        self.assertEqual(error.exception.status_code, 502)
        self.assertIn("Expected property name", error.exception.detail)

    def test_extracts_only_youtube_playlist_ids(self) -> None:
        self.assertEqual(
            extract_youtube_playlist_id("https://www.youtube.com/playlist?list=PLabcdefghij"),
            "PLabcdefghij",
        )
        self.assertEqual(extract_youtube_playlist_id("PLabcdefghij"), "PLabcdefghij")
        with self.assertRaises(HTTPException):
            extract_youtube_playlist_id("https://example.com/playlist?list=PLabcdefghij")

    def test_loads_public_youtube_playlist_without_credentials(self) -> None:
        playlist_info = {
            "title": "Example playlist",
            "entries": [
                {
                    "id": "video123",
                    "title": "Example song",
                    "channel": "Example artist",
                    "duration": 185,
                    "thumbnail": "https://i.ytimg.com/vi/video123/default.jpg",
                }
            ],
        }
        with patch("main.yt_dlp.YoutubeDL") as youtube_dl:
            youtube_dl.return_value.__enter__.return_value.extract_info.return_value = playlist_info

            playlist = load_youtube_playlist("PLabcdefghij")

        self.assertEqual(playlist["playlistName"], "Example playlist")
        self.assertEqual(playlist["tracks"][0]["artist"], "Example artist")
        self.assertEqual(playlist["tracks"][0]["durationSeconds"], 185)
        options = youtube_dl.call_args.args[0]
        self.assertEqual(options["extract_flat"], "in_playlist")
        self.assertNotIn("cookiefile", options)


class YouTubePreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.song = YouTubePreviewRequest(title="Song", artist="Artist", duration_seconds=120)
        self.response = httpx.Response(
            200,
            json={"items": [
                {"id": {"videoId": "abcdefghijk"}, "snippet": {"title": "Song", "channelTitle": "Artist"}},
                {"id": {"videoId": "not-valid"}, "snippet": {"title": "Invalid", "channelTitle": "Artist"}},
            ]},
            request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/search"),
        )
        self.details = httpx.Response(
            200,
            json={"items": [{"id": "abcdefghijk", "contentDetails": {"duration": "PT2M"}}]},
            request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/videos"),
        )

    def test_search_uses_key_and_granite_selects_only_returned_video(self) -> None:
        with (
            patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
            patch("main.httpx.get", side_effect=[self.response, self.details]) as search,
            patch("main.call_cloudflare_worker", return_value={"video_id": "abcdefghijk", "confidence": "high"}) as model,
        ):
            result = find_youtube_preview(self.song)
        self.assertEqual(result["suggested_video_id"], "abcdefghijk")
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(search.call_args_list[0].kwargs["headers"]["X-Goog-Api-Key"], "test-key")
        self.assertEqual(search.call_args_list[0].kwargs["params"]["videoEmbeddable"], "true")
        self.assertEqual(search.call_args_list[1].kwargs["params"]["id"], "abcdefghijk")
        self.assertEqual(result["candidates"][0]["duration_seconds"], 120)
        self.assertEqual(model.call_args.kwargs["model"], CHAT_MODEL)
        self.assertNotIn("test-key", str(model.call_args))

    def test_local_provider_uses_the_global_ollama_selection(self) -> None:
        request = YouTubePreviewRequest(
            title="Song",
            artist="Artist",
            duration_seconds=120,
            provider="local",
            localModels=["qwen3:latest", "gemma3:latest"],
            ollamaUrl="http://host.docker.internal:11434",
        )
        with (
            patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
            patch("main.httpx.get", side_effect=[self.response, self.details]),
            patch("main.list_ollama_models", return_value=["qwen3:latest", "gemma3:latest"]),
            patch("main.call_ollama", return_value={"video_id": "abcdefghijk", "confidence": "high"}) as model,
            patch("main.call_cloudflare_worker") as cloud,
        ):
            result = find_youtube_preview(request)

        self.assertEqual(result["suggested_video_id"], "abcdefghijk")
        self.assertEqual(model.call_args.kwargs["model"], "qwen3:latest")
        self.assertEqual(model.call_args.kwargs["ollama_url"], "http://host.docker.internal:11434")
        cloud.assert_not_called()

    def test_missing_key_and_search_errors_are_explicit(self) -> None:
        with patch.dict("os.environ", {"YOUTUBE_API_KEY": ""}):
            with self.assertRaises(HTTPException) as error:
                find_youtube_preview(self.song)
        self.assertEqual(error.exception.status_code, 503)
        failure = httpx.Response(403, request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/search"))
        with patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}), patch("main.httpx.get", return_value=failure):
            with self.assertRaises(HTTPException) as error:
                find_youtube_preview(self.song)
        self.assertEqual(error.exception.status_code, 502)
        self.assertNotIn("test-key", error.exception.detail)

    def test_untrusted_or_unavailable_model_keeps_results_selectable(self) -> None:
        for result in ({"video_id": "invented-id"}, HTTPException(status_code=502, detail="failure")):
            with (
                patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
                patch("main.httpx.get", side_effect=[self.response, self.details]),
                patch("main.call_cloudflare_worker", side_effect=result if isinstance(result, Exception) else None,
                      return_value=result),
            ):
                response = find_youtube_preview(self.song)
            self.assertIsNone(response["suggested_video_id"])
            self.assertIsNotNone(response["warning"])
            self.assertEqual(response["candidates"][0]["video_id"], "abcdefghijk")

    def test_empty_search_does_not_call_matching_model(self) -> None:
        empty = httpx.Response(
            200,
            json={"items": []},
            request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/search"),
        )
        with (
            patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
            patch("main.httpx.get", return_value=empty),
            patch("main.call_cloudflare_worker") as model,
        ):
            result = find_youtube_preview(self.song)
        self.assertEqual(result["candidates"], [])
        model.assert_not_called()

    def test_preview_http_endpoint_returns_search_results(self) -> None:
        with (
            patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
            patch("main.httpx.get", side_effect=[self.response, self.details]),
            patch("main.call_cloudflare_worker", return_value={"video_id": "abcdefghijk", "confidence": "high"}),
        ):
            response = TestClient(app).post("/api/youtube/preview", json={"title": "Song", "artist": "Artist", "duration_seconds": 120})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["suggested_video_id"], "abcdefghijk")

    def test_long_video_cannot_be_auto_selected_but_remains_an_option(self) -> None:
        search = httpx.Response(
            200,
            json={"items": [
                {"id": {"videoId": "abcdefghijk"}, "snippet": {"title": "Song", "channelTitle": "Artist"}},
                {"id": {"videoId": "zyxwvutsrqp"}, "snippet": {"title": "Interview", "channelTitle": "Artist"}},
            ]},
            request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/search"),
        )
        details = httpx.Response(
            200,
            json={"items": [
                {"id": "abcdefghijk", "contentDetails": {"duration": "PT2M30S"}},
                {"id": "zyxwvutsrqp", "contentDetails": {"duration": "PT15M"}},
            ]},
            request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/videos"),
        )
        with (
            patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
            patch("main.httpx.get", side_effect=[search, details]),
            patch("main.call_cloudflare_worker", return_value={"video_id": "zyxwvutsrqp", "confidence": "high"}) as model,
        ):
            result = find_youtube_preview(self.song)
        self.assertIsNone(result["suggested_video_id"])
        self.assertEqual([item["duration_seconds"] for item in result["candidates"]], [150, 900])
        self.assertEqual([item["duration_match"] for item in result["candidates"]], [True, False])
        self.assertNotIn("zyxwvutsrqp", model.call_args.args[1])

    def test_low_or_missing_model_confidence_requires_user_choice(self) -> None:
        for match in ({"video_id": "abcdefghijk", "confidence": "low"}, {"video_id": "abcdefghijk"}):
            with (
                patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
                patch("main.httpx.get", side_effect=[self.response, self.details]),
                patch("main.call_cloudflare_worker", return_value=match),
            ):
                result = find_youtube_preview(self.song)
            self.assertIsNone(result["suggested_video_id"])
            self.assertTrue(result["candidates"])

    def test_unavailable_duration_data_keeps_choices_without_auto_play(self) -> None:
        failure = httpx.Response(403, request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/videos"))
        with (
            patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
            patch("main.httpx.get", side_effect=[self.response, failure]),
            patch("main.call_cloudflare_worker") as model,
        ):
            result = find_youtube_preview(self.song)
        self.assertIsNone(result["suggested_video_id"])
        self.assertIsNone(result["candidates"][0]["duration_seconds"])
        self.assertIn("duration", result["warning"].lower())
        model.assert_not_called()

    def test_outside_duration_tolerance_or_unknown_track_length_requires_choice(self) -> None:
        details = httpx.Response(
            200,
            json={"items": [{"id": "abcdefghijk", "contentDetails": {"duration": "PT2M31S"}}]},
            request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/videos"),
        )
        for song in (self.song, YouTubePreviewRequest(title="Song", artist="Artist")):
            with (
                patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
                patch("main.httpx.get", side_effect=[self.response, details]),
                patch("main.call_cloudflare_worker") as model,
            ):
                result = find_youtube_preview(song)
            self.assertIsNone(result["suggested_video_id"])
            self.assertEqual(result["candidates"][0]["duration_seconds"], 151)
            self.assertEqual(result["candidates"][0]["duration_match"], False if song.duration_seconds else None)
            model.assert_not_called()

    def test_longer_tracks_use_proportional_duration_tolerance(self) -> None:
        song = YouTubePreviewRequest(title="Song", artist="Artist", duration_seconds=600)
        for duration, matches in (("PT12M30S", True), ("PT12M31S", False)):
            details = httpx.Response(
                200,
                json={"items": [{"id": "abcdefghijk", "contentDetails": {"duration": duration}}]},
                request=httpx.Request("GET", "https://www.googleapis.com/youtube/v3/videos"),
            )
            with (
                patch.dict("os.environ", {"YOUTUBE_API_KEY": "test-key"}),
                patch("main.httpx.get", side_effect=[self.response, details]),
                patch("main.call_cloudflare_worker", return_value={"video_id": "abcdefghijk", "confidence": "high"}) as model,
            ):
                result = find_youtube_preview(song)
            self.assertEqual(result["candidates"][0]["duration_match"], matches)
            self.assertEqual(result["suggested_video_id"], "abcdefghijk" if matches else None)
            self.assertEqual(model.called, matches)


class LocalModelProviderTests(unittest.TestCase):
    def test_model_list_endpoint_returns_installed_ollama_models(self) -> None:
        response = httpx.Response(
            200,
            json={"models": [{"name": "qwen3:latest"}, {"name": "gemma3:latest"}]},
            request=httpx.Request("GET", "http://ollama:11434/api/tags"),
        )
        with patch("main.httpx.get", return_value=response):
            self.assertEqual(
                ai_models(),
                {
                    "localModels": ["qwen3:latest", "gemma3:latest"],
                    "ollamaUrl": OLLAMA_URL.rstrip("/"),
                },
            )

    def test_local_ollama_addresses_allow_internal_and_private_hosts(self) -> None:
        self.assertEqual(
            resolve_ollama_url("http://host.docker.internal:11434"),
            "http://host.docker.internal:11434",
        )
        self.assertEqual(
            resolve_ollama_url("http://192.168.1.40:11434"),
            "http://192.168.1.40:11434",
        )
        self.assertEqual(resolve_ollama_url(""), OLLAMA_URL.rstrip("/"))

    def test_local_ollama_addresses_reject_public_hosts_and_non_root_paths(self) -> None:
        for address in ("https://example.com", "http://192.168.1.40:11434/admin"):
            with self.subTest(address=address), self.assertRaises(HTTPException) as error:
                resolve_ollama_url(address)
            self.assertEqual(error.exception.status_code, 422)

    def test_model_list_endpoint_reports_ollama_unavailable(self) -> None:
        request = httpx.Request("GET", "http://ollama:11434/api/tags")
        with (
            patch("main.httpx.get", side_effect=httpx.ConnectError("connection refused", request=request)),
            self.assertRaises(HTTPException) as error,
        ):
            ai_models()

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("Ollama is unavailable", error.exception.detail)

    def test_local_request_accepts_one_or_two_installed_models_in_order(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return JSON.",
            userContent="Hello",
            provider="local",
            localModels=["qwen3:latest", "gemma3:latest"],
        )
        with patch("main.list_ollama_models", return_value=["qwen3:latest", "gemma3:latest"]):
            self.assertEqual(
                select_request_models(request),
                ["qwen3:latest", "gemma3:latest"],
            )

    def test_local_request_rejects_models_that_are_not_installed(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return JSON.",
            userContent="Hello",
            provider="local",
            localModels=["missing-model"],
        )
        with (
            patch("main.list_ollama_models", return_value=["qwen3:latest"]),
            self.assertRaises(HTTPException) as error,
        ):
            select_request_models(request)

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("not installed", error.exception.detail)

    def test_ollama_chat_uses_selected_model_and_parses_json(self) -> None:
        response = httpx.Response(
            200,
            json={"message": {"content": '{"reply":"Hello!"}'}},
            request=httpx.Request("POST", "http://ollama:11434/api/chat"),
        )
        with patch("main.httpx.post", return_value=response) as ollama:
            result = call_ollama("Return JSON.", "Say hello.", model="qwen3:latest", max_tokens=128)

        self.assertEqual(result, {"reply": "Hello!"})
        self.assertEqual(ollama.call_args.args[0], "http://ollama:11434/api/chat")
        payload = ollama.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "qwen3:latest")
        self.assertEqual(payload["format"], "json")
        self.assertEqual(payload["options"]["num_predict"], 128)
        self.assertFalse(payload["stream"])

    def test_local_assistant_request_uses_selected_primary_without_cloud_fallback(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return a reply.",
            userContent='NEW LISTENER MESSAGE: "Hello"',
            task="chat",
            skipCatalog=True,
            provider="local",
            localModels=["qwen3:latest", "gemma3:latest"],
            ollamaUrl="http://host.docker.internal:11434",
        )
        with (
            patch("main.list_ollama_models", return_value=["qwen3:latest", "gemma3:latest"]),
            patch("main.call_ollama", return_value={"reply": "Hi"}) as ollama,
            patch("main.call_cloudflare_worker") as cloud,
        ):
            result = assistant_json(request)

        self.assertEqual(result["provider"], "local")
        self.assertEqual(result["model"], "qwen3:latest")
        self.assertEqual(result["result"], {"reply": "Hi"})
        self.assertEqual(ollama.call_args.kwargs["model"], "qwen3:latest")
        self.assertEqual(ollama.call_args.kwargs["ollama_url"], "http://host.docker.internal:11434")
        cloud.assert_not_called()

    def test_local_assistant_retries_with_selected_fallback_model(self) -> None:
        request = AssistantRequest(
            systemInstruction="Return a reply.",
            userContent='NEW LISTENER MESSAGE: "Hello"',
            task="chat",
            skipCatalog=True,
            provider="local",
            localModels=["qwen3:latest", "gemma3:latest"],
        )
        with (
            patch("main.list_ollama_models", return_value=["qwen3:latest", "gemma3:latest"]),
            patch(
                "main.call_ollama",
                side_effect=[
                    HTTPException(status_code=502, detail="Invalid model response."),
                    {"reply": "Hello!"},
                ],
            ) as ollama,
        ):
            result = assistant_json(request)

        self.assertEqual(result["model"], "gemma3:latest")
        self.assertEqual(ollama.call_count, 2)
        self.assertEqual(ollama.call_args_list[0].kwargs["model"], "qwen3:latest")
        self.assertEqual(ollama.call_args_list[1].kwargs["model"], "gemma3:latest")

    def test_local_assistant_can_request_a_second_opinion_with_local_schema(self) -> None:
        request = AssistantRequest(
            systemInstruction='Return JSON with "consult_gemma": false.',
            userContent='NEW LISTENER MESSAGE: "Hello"',
            task="chat",
            skipCatalog=True,
            provider="local",
            localModels=["qwen3:latest", "gemma3:latest"],
        )
        with (
            patch("main.list_ollama_models", return_value=["qwen3:latest", "gemma3:latest"]),
            patch(
                "main.call_ollama",
                side_effect=[
                    {"reply": "Draft.", "consult_alternate_model": True},
                    {"reply": "Final answer."},
                ],
            ) as ollama,
        ):
            result = assistant_json(request)

        self.assertEqual(result["result"], {"reply": "Final answer."})
        self.assertEqual(result["model"], "gemma3:latest")
        self.assertIn('"consult_alternate_model": false', ollama.call_args_list[0].args[0])
        self.assertNotIn('"consult_gemma": false', ollama.call_args_list[0].args[0])


if __name__ == "__main__":
    unittest.main()
