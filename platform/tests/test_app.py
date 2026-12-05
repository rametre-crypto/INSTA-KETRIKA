import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import app as platform_app


class PlatformAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        platform_app.INSTANCE_DIR = Path(self.temp_dir.name)
        platform_app.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        platform_app.CONTROL_DB_PATH = Path(self.temp_dir.name) / "control.sqlite3"
        platform_app.WORKSPACES_DIR = Path(self.temp_dir.name) / "workspaces"
        platform_app.DATABASE_URL = None
        platform_app.SESSION_PATH = Path(self.temp_dir.name) / "session.enc"
        platform_app.DEFAULT_WORKSPACE_ID = None
        platform_app.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        platform_app.initialize_database()
        self.client = platform_app.app.test_client()
        with platform_app.control_db() as connection:
            connection.execute(
                "INSERT INTO users (workspace_id, email, full_name, password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, 'manager', ?)",
                (
                    platform_app.DEFAULT_WORKSPACE_ID,
                    "manager@example.test",
                    "Manager Test",
                    platform_app.generate_password_hash("test-password-123"),
                    platform_app.utc_now(),
                ),
            )
        self.client.post(
            "/login",
            data={"email": "manager@example.test", "password": "test-password-123"},
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def add_va(self, name, username):
        response = self.client.post("/vas", data={"va_name": name, "username": username})
        self.assertEqual(response.status_code, 302)
        with platform_app.database() as connection:
            return connection.execute(
                "SELECT id FROM va_accounts WHERE va_name=?",
                (name,),
            ).fetchone()["id"]

    def add_profile(self):
        self.client.post("/niches", data={"name": "Mode"})
        with platform_app.database() as connection:
            niche_id = connection.execute("SELECT id FROM niches WHERE name='Mode'").fetchone()["id"]
        response = self.client.post(
            "/profiles",
            data={"niche_id": niche_id, "username": "@compte_mode"},
        )
        self.assertEqual(response.status_code, 302)
        with platform_app.database() as connection:
            return connection.execute("SELECT id FROM niche_profiles WHERE username='compte_mode'").fetchone()["id"]

    def test_niche_hashtags_are_validated_and_saved(self):
        self.client.post("/niches", data={"name": "Mode"})
        with platform_app.database() as connection:
            niche_id = connection.execute("SELECT id FROM niches WHERE name='Mode'").fetchone()["id"]

        response = self.client.post(
            f"/niches/{niche_id}/hashtags",
            data={"hashtags": "#mode, été, mode"},
        )
        self.assertEqual(response.status_code, 302)
        with platform_app.database() as connection:
            hashtags = connection.execute(
                "SELECT hashtag FROM niche_hashtags WHERE niche_id=? ORDER BY hashtag",
                (niche_id,),
            ).fetchall()
        self.assertEqual([row["hashtag"] for row in hashtags], ["mode", "été"])

        self.client.post(
            f"/niches/{niche_id}/hashtags",
            data={"hashtags": "mode, style, createur, tendance"},
        )
        with platform_app.database() as connection:
            unchanged = connection.execute(
                "SELECT hashtag FROM niche_hashtags WHERE niche_id=? ORDER BY hashtag",
                (niche_id,),
            ).fetchall()
        self.assertEqual([row["hashtag"] for row in unchanged], ["mode", "été"])

    def test_hashtag_discovery_recommends_active_viral_public_accounts(self):
        self.add_profile()
        with platform_app.database() as connection:
            niche_id = connection.execute("SELECT id FROM niches WHERE name='Mode'").fetchone()["id"]
        response = self.client.post(
            f"/niches/{niche_id}/hashtags",
            data={"hashtags": "mode"},
        )
        self.assertEqual(response.status_code, 302)

        now = datetime.now(timezone.utc)

        def reel(
            media_id,
            username,
            view_count,
            product_type="clips",
            is_private=False,
            published_at=None,
        ):
            return SimpleNamespace(
                pk=media_id,
                code=media_id,
                product_type=product_type,
                taken_at=published_at or now,
                view_count=view_count,
                play_count=None,
                user=SimpleNamespace(username=username, is_private=is_private),
            )

        client = Mock()
        client.hashtag_medias_reels_v1.return_value = [
            reel("viral-reel", "viral_creator", 6000),
            reel("private-reel", "private_creator", 50000, is_private=True),
            reel("photo", "photo_creator", 50000, product_type="feed"),
            reel("known-reel", "compte_mode", 50000),
            reel("inactive-reel", "inactive_creator", 90000, published_at=now - timedelta(days=8)),
        ]
        client.user_info_by_username.return_value = SimpleNamespace(
            username="viral_creator",
            is_private=False,
            follower_count=2000,
        )

        observed, failures = platform_app.discover_niche_accounts(client)

        self.assertEqual((observed, failures), (1, []))
        client.hashtag_medias_reels_v1.assert_called_once_with("mode", amount=12)
        client.user_info_by_username.assert_called_once_with("viral_creator", use_cache=False)
        with platform_app.database() as connection:
            candidate = connection.execute(
                "SELECT id, username FROM discovered_profiles WHERE niche_id=?",
                (niche_id,),
            ).fetchone()
            stored_reel = connection.execute(
                "SELECT view_count, permalink FROM discovered_reels WHERE discovered_profile_id=?",
                (candidate["id"],),
            ).fetchone()
            tracked_before_review = connection.execute(
                "SELECT COUNT(*) FROM niche_profiles WHERE username='viral_creator'"
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO discovered_profile_snapshots
                    (discovered_profile_id, followers_count, synced_at)
                VALUES (?, 1000, ?)
                """,
                (candidate["id"], (now - timedelta(days=8)).isoformat()),
            )
        self.assertEqual(candidate["username"], "viral_creator")
        self.assertEqual(stored_reel["view_count"], 6000)
        self.assertEqual(stored_reel["permalink"], "https://www.instagram.com/reel/viral-reel/")
        self.assertEqual(tracked_before_review, 0)

        page = self.client.get("/?view=recommendations")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"@viral_creator", page.data)
        self.assertIn("Signaux croisés".encode("utf-8"), page.data)
        self.assertIn(b"+100.0% en 7 jours", page.data)
        self.assertIn(b"3.0", page.data)
        self.assertIn("Ajouter à la veille".encode("utf-8"), page.data)

        self.client.post(
            "/profiles",
            data={"niche_id": niche_id, "username": "viral_creator"},
        )
        with platform_app.database() as connection:
            tracked = connection.execute(
                "SELECT COUNT(*) AS count FROM niche_profiles WHERE username='viral_creator'"
            ).fetchone()["count"]
        self.assertEqual(tracked, 1)
        reviewed_page = self.client.get("/?view=recommendations")
        self.assertEqual(reviewed_page.data.count(b'class="discovery-card"'), 0)

    def test_explore_feed_scan_saves_recent_public_reel_for_selected_niche(self):
        self.client.post("/niches", data={"name": "Mode"})
        with platform_app.database() as connection:
            niche_id = connection.execute("SELECT id FROM niches WHERE name='Mode'").fetchone()["id"]
        now = datetime.now(timezone.utc)
        explore_reel = SimpleNamespace(
            pk="explore-reel",
            code="explore-reel",
            product_type="clips",
            taken_at=now,
            view_count=3000,
            play_count=3000,
            user=SimpleNamespace(username="explore_creator", is_private=False),
        )
        private_reel = SimpleNamespace(
            pk="private-reel",
            code="private-reel",
            product_type="clips",
            taken_at=now,
            view_count=9000,
            play_count=9000,
            user=SimpleNamespace(username="private_creator", is_private=True),
        )
        client = Mock()
        client.explore_reels.return_value = [explore_reel, private_reel]
        client.user_info_by_username.return_value = SimpleNamespace(
            username="explore_creator",
            is_private=False,
            follower_count=1000,
        )

        with patch.object(platform_app, "load_instagram_client", return_value=client):
            response = self.client.post(f"/niches/{niche_id}/discover-feed")

        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/?view=recommendations", response.headers["Location"])
        client.explore_reels.assert_called_once_with(amount=10)
        client.user_info_by_username.assert_called_once_with("explore_creator", use_cache=False)
        with platform_app.database() as connection:
            candidate_count = connection.execute(
                "SELECT COUNT(*) FROM discovered_profiles WHERE niche_id=? AND username='explore_creator'",
                (niche_id,),
            ).fetchone()[0]
            private_count = connection.execute(
                "SELECT COUNT(*) FROM discovered_profiles WHERE username='private_creator'"
            ).fetchone()[0]
        self.assertEqual(candidate_count, 1)
        self.assertEqual(private_count, 0)

        page = self.client.get("/?view=recommendations")
        self.assertIn(b"@explore_creator", page.data)
        self.assertIn("Analyser le flux Explorer".encode("utf-8"), self.client.get("/?view=niches").data)

    def test_follow_flag_is_scoped_to_the_va_and_can_be_cleared(self):
        va_one = self.add_va("VA 1", "compte_va_1")
        va_two = self.add_va("VA 2", "compte_va_2")
        profile_id = self.add_profile()

        self.client.post(
            f"/follow/{va_one}/{profile_id}",
            data={"state": "following"},
        )

        with platform_app.database() as connection:
            states = connection.execute(
                "SELECT va_account_id, state FROM follow_states WHERE niche_profile_id=?",
                (profile_id,),
            ).fetchall()
        self.assertEqual([(row["va_account_id"], row["state"]) for row in states], [(va_one, "following")])
        self.assertNotIn((va_two, "following"), [(row["va_account_id"], row["state"]) for row in states])

        self.client.post(
            f"/follow/{va_one}/{profile_id}",
            data={"state": "unknown"},
        )
        with platform_app.database() as connection:
            remaining = connection.execute(
                "SELECT COUNT(*) AS count FROM follow_states WHERE niche_profile_id=?",
                (profile_id,),
            ).fetchone()["count"]
        self.assertEqual(remaining, 0)
        self.assertNotEqual(va_one, va_two)

    def test_invalid_instagram_username_is_rejected(self):
        self.client.post("/niches", data={"name": "Mode"})
        with platform_app.database() as connection:
            niche_id = connection.execute("SELECT id FROM niches WHERE name='Mode'").fetchone()["id"]

        self.client.post(
            "/profiles",
            data={"niche_id": niche_id, "username": "not a valid handle"},
        )
        with platform_app.database() as connection:
            count = connection.execute("SELECT COUNT(*) AS count FROM niche_profiles").fetchone()["count"]
        self.assertEqual(count, 0)

    def test_media_view_count_uses_play_count_when_view_count_is_default_zero(self):
        self.assertEqual(
            platform_app.media_view_count(SimpleNamespace(view_count=0, play_count=321)),
            321,
        )
        self.assertEqual(
            platform_app.media_view_count(SimpleNamespace(view_count=0, play_count=0)),
            0,
        )
        self.assertEqual(
            platform_app.media_view_count(SimpleNamespace(view_count=100, play_count=321)),
            100,
        )
        self.assertIsNone(
            platform_app.media_view_count(
                SimpleNamespace(media_type=8, view_count=0, play_count=0)
            )
        )
        self.assertEqual(
            platform_app.media_view_count(
                SimpleNamespace(media_type=8, view_count=456, play_count=None)
            ),
            456,
        )

    def test_saving_carousel_marks_unavailable_views_as_unknown(self):
        carousel = SimpleNamespace(
            pk="carousel-1",
            code="short-carousel",
            product_type="feed",
            media_type=8,
            view_count=0,
            play_count=0,
            caption_text="carousel",
            taken_at=datetime.now(timezone.utc),
            like_count=30,
            comment_count=4,
        )
        with platform_app.database() as connection:
            platform_app.save_posts(connection, "niche", 1, [carousel])
            saved = connection.execute(
                "SELECT media_type, view_count, like_count, comments_count FROM recent_posts"
            ).fetchone()

        self.assertEqual(saved["media_type"], "carousel")
        self.assertIsNone(saved["view_count"])
        self.assertEqual((saved["like_count"], saved["comments_count"]), (30, 4))

    def test_saving_carousel_keeps_public_view_count(self):
        carousel = SimpleNamespace(
            pk="carousel-public",
            code="public-carousel",
            product_type="feed",
            media_type=8,
            view_count=456,
            play_count=None,
            caption_text="carousel",
            taken_at=datetime.now(timezone.utc),
            like_count=30,
            comment_count=4,
        )
        with platform_app.database() as connection:
            platform_app.save_posts(connection, "va", 1, [carousel])
            saved = connection.execute(
                "SELECT media_type, view_count FROM recent_posts"
            ).fetchone()

        self.assertEqual(saved["media_type"], "carousel")
        self.assertEqual(saved["view_count"], 456)

    def test_session_settings_are_encrypted_at_rest(self):
        old_key = os.environ.get("SESSION_ENCRYPTION_KEY")
        os.environ["SESSION_ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
        try:
            settings = {"authorization_data": {"ds_user_id": "123"}, "cookies": {"sessionid": "secret-cookie"}}
            platform_app.save_session(settings)
            self.assertNotIn(b"secret-cookie", platform_app.SESSION_PATH.read_bytes())

            client = Mock()
            with patch.object(platform_app, "Client", return_value=client):
                self.assertIs(platform_app.load_instagram_client(), client)
            client.set_settings.assert_called_once_with(settings)
        finally:
            if old_key is None:
                os.environ.pop("SESSION_ENCRYPTION_KEY", None)
            else:
                os.environ["SESSION_ENCRYPTION_KEY"] = old_key

    def test_daily_sync_saves_va_and_niche_snapshots_and_deltas(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        sync_counts = {"compte_va": 0, "compte_mode": 0}
        client = Mock()

        def user_info(username, use_cache=False):
            sync_counts[username] += 1
            base = 120 if username == "compte_va" else 450
            delta = 5 if username == "compte_va" else 10
            return SimpleNamespace(
                pk=f"id-{username}",
                follower_count=base + delta * (sync_counts[username] - 1),
                media_count=8,
            )

        def user_medias(user_id, amount):
            code = user_id.removeprefix("id-")
            return [
                SimpleNamespace(
                    pk=f"post-{code}",
                    code=f"short-{code}",
                    product_type="clips",
                    view_count=0 if code == "compte_va" else 321,
                    play_count=321 if code == "compte_va" else None,
                    caption_text="sample",
                    taken_at=datetime.now(timezone.utc),
                    like_count=12,
                    comment_count=3,
                    media_type=2,
                )
            ]

        client.user_info_by_username.side_effect = user_info
        client.user_medias.side_effect = user_medias
        with patch.object(platform_app, "load_instagram_client", return_value=client):
            first_sync = platform_app.sync_all()
            second_sync = platform_app.sync_all()

        self.assertEqual(first_sync, (2, 0, []))
        self.assertEqual(second_sync, (2, 0, []))
        with platform_app.database() as connection:
            va_values = connection.execute(
                """
                SELECT followers_count FROM account_snapshots
                WHERE va_account_id=? ORDER BY id DESC LIMIT 2
                """,
                (va_id,),
            ).fetchall()
            niche_latest = connection.execute(
                """
                SELECT followers_count FROM profile_snapshots
                WHERE niche_profile_id=? ORDER BY id DESC LIMIT 1
                """,
                (profile_id,),
            ).fetchone()["followers_count"]
            post = connection.execute(
                """
                SELECT p.id, p.view_count, p.permalink
                FROM recent_posts p WHERE p.owner_type='niche'
                """
            ).fetchone()
            va_post = connection.execute("SELECT view_count FROM recent_posts WHERE owner_type='va'").fetchone()
            metric_snapshot = connection.execute(
                """
                SELECT COUNT(*) AS count, MAX(view_count) AS view_count,
                    MAX(followers_count) AS followers_count
                FROM post_metric_snapshots WHERE recent_post_id=?
                """,
                (post["id"],),
            ).fetchone()
        self.assertEqual([row["followers_count"] for row in va_values], [125, 120])
        self.assertEqual(niche_latest, 460)
        self.assertEqual(post["view_count"], 321)
        self.assertEqual(post["permalink"], "https://www.instagram.com/reel/short-compte_mode/")
        self.assertEqual(va_post["view_count"], 321)
        self.assertEqual(
            (metric_snapshot["count"], metric_snapshot["view_count"], metric_snapshot["followers_count"]),
            (1, 321, 460),
        )

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"125", dashboard.data)
        self.assertIn(b"followers-chart-title", dashboard.data)
        self.assertIn(b"publications-chart-title", dashboard.data)
        accounts_view = self.client.get("/?view=accounts")
        recommendations_view = self.client.get("/?view=recommendations")
        self.assertIn(b"+5 / jour", accounts_view.data)
        self.assertIn(b'href="https://www.instagram.com/compte_va/"', accounts_view.data)
        self.assertIn(b'class="button button-small va-account-link"', accounts_view.data)
        self.assertIn(b"321 vues", accounts_view.data)
        self.assertNotIn("shadowban possible".encode("utf-8"), accounts_view.data)
        self.assertIn(b"+10", recommendations_view.data)

    def test_post_metric_snapshots_upsert_per_paris_day(self):
        profile_id = self.add_profile()
        with platform_app.database() as connection:
            post_id = connection.execute(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                VALUES ('niche', ?, 'snapshot-post', 'clips', ?, 100, ?)
                """,
                (profile_id, platform_app.utc_now(), platform_app.utc_now()),
            ).lastrowid
            observed_at = datetime.now(timezone.utc).replace(
                hour=10,
                minute=0,
                second=0,
                microsecond=0,
            )
            for offset, views in ((0, 100), (2, 200), (26, 300)):
                platform_app.save_post_metric_snapshot(
                    connection,
                    post_id,
                    observed_at + timedelta(hours=offset),
                    500,
                    views,
                    20,
                    2,
                )
            snapshots = connection.execute(
                """
                SELECT observation_date, view_count, followers_count
                FROM post_metric_snapshots WHERE recent_post_id=?
                ORDER BY observation_date
                """,
                (post_id,),
            ).fetchall()

        self.assertEqual(len(snapshots), 2)
        self.assertEqual([row["view_count"] for row in snapshots], [200, 300])
        self.assertEqual([row["followers_count"] for row in snapshots], [500, 500])

    def test_telegram_report_shows_requested_summary_and_slots(self):
        va_id = self.add_va("VA active", "va_active")
        self.add_va("VA sans relevé", "va_non_sync")
        profile_id = self.add_profile()
        now = datetime.now(timezone.utc)

        with platform_app.database() as connection:
            for followers, synced_at in (
                (500, (now - timedelta(days=1)).isoformat()),
                (525, now.isoformat()),
            ):
                connection.execute(
                    """
                    INSERT INTO account_snapshots
                        (va_account_id, followers_count, media_count, synced_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (va_id, followers, 12, synced_at),
                )
            connection.execute(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                VALUES ('va', ?, 'low-reel', 'clips', ?, 42, ?)
                """,
                (va_id, (now - timedelta(days=1)).isoformat(), now.isoformat()),
            )
            carousel_published_at = now - timedelta(hours=12)
            connection.execute(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, permalink, published_at,
                     view_count, like_count, comments_count, synced_at)
                VALUES ('va', ?, 'latest-carousel', 'carousel', ?, ?, 763, 18, 3, ?)
                """,
                (
                    va_id,
                    "https://www.instagram.com/p/latest-carousel/",
                    carousel_published_at.isoformat(),
                    now.isoformat(),
                ),
            )
            for index, views in enumerate((120, 600, 180)):
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, ?, ?)
                    """,
                    (
                        profile_id,
                        f"mode-reel-{index}",
                        (now - timedelta(days=index + 1)).isoformat(),
                        views,
                        now.isoformat(),
                    ),
                )
            connection.execute("INSERT INTO niches (name, created_at) VALUES ('Cuisine', ?)", (now.isoformat(),))
            cuisine_id = connection.execute("SELECT id FROM niches WHERE name='Cuisine'").fetchone()["id"]
            cuisine_profile_id = connection.execute(
                "INSERT INTO niche_profiles (niche_id, username, created_at) VALUES (?, 'cuisine_va', ?)",
                (cuisine_id, now.isoformat()),
            ).lastrowid
            for index in range(2):
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, 10000, ?)
                    """,
                    (
                        cuisine_profile_id,
                        f"cuisine-reel-{index}",
                        (now - timedelta(days=index + 1)).isoformat(),
                        now.isoformat(),
                    ),
                )

        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            report = platform_app.build_telegram_report()
        self.assertNotIn("🔄 Sync :", report)
        self.assertNotIn("2 derniers <100 vues", report)
        self.assertIn("━━━━━━━━━━━━━━━━━━━━", report)
        self.assertNotIn("\n\n\n", report)
        self.assertIn("👤 SYNTHÈSE DES COMPTES VA", report)
        self.assertIn("⏰ HORAIRES À TESTER · HEURE DE PARIS", report)
        self.assertIn("Nb : N’oublie pas de prendre en compte le décalage horaire.", report)
        self.assertIn(
            "Ces horaires sont calculés à partir des publications observées dans les profils de la même niche.",
            report,
        )
        self.assertNotIn("TES MISSIONS DU JOUR", report)
        self.assertNotIn("OBJECTIF DU JOUR", report)
        self.assertNotIn("Conseil du coach", report)
        self.assertIn("Bon travail et bonne progression !!!💸", report)
        self.assertIn("VA active (@va_active)", report)
        self.assertIn("🔗 Lien : https://www.instagram.com/va_active/", report)
        self.assertIn("- Followers : 525 abonnés (+25 depuis le relevé précédent)", report)
        self.assertIn("- Publications : 12 posts", report)
        self.assertIn("- Statut : 🔴 Faible portée après 5 h", report)
        self.assertIn("Activité :", report)
        self.assertLess(report.index("- ⏰ Dernier Reel"), report.index("🕒 Synchronisé (@va_active)"))
        self.assertIn("+25 depuis le relevé précédent", report)
        expected_reel_publication = (now - timedelta(days=1)).astimezone(platform_app.FRENCH_TIMEZONE).strftime(
            "%d/%m à %H:%M"
        )
        expected_carousel_publication = carousel_published_at.astimezone(
            platform_app.FRENCH_TIMEZONE
        ).strftime("%d/%m à %H:%M")
        self.assertIn(f"- ⏰ Dernier Reel : 42 vues · publié le {expected_reel_publication}", report)
        self.assertIn("relevé après 24 h", report)
        self.assertIn(
            f"- ⏰ Dernier carrousel : 763 vues publiques · publié le {expected_carousel_publication} "
            "(18 likes + 3 commentaires)",
            report,
        )
        self.assertIn("🔴 Faible portée après 5 h", report)
        self.assertNotIn("Gemini indisponible", report)
        self.assertNotIn("Vérifie la portée du dernier Reel", report)
        self.assertIn("VA sans relevé (@va_non_sync)", report)
        self.assertIn("- Followers : aucun relevé disponible", report)
        expected_sync = platform_app.format_french_long_datetime(
            now.astimezone(platform_app.FRENCH_TIMEZONE)
        )
        self.assertIn(f"🕒 Synchronisé (@va_active) : {expected_sync}", report)
        self.assertIn("📍 Mode", report)
        self.assertNotIn("Niches à prioriser", report)
        self.assertNotIn("ratio médian vues/abonnés", report)

    def test_telegram_reel_status_thresholds_and_priority(self):
        self.assertIn("🕒 En observation", platform_app.telegram_reel_status(99, None, 4.99))
        self.assertNotIn("🔴", platform_app.telegram_reel_status(99, None, 4.99))
        self.assertIn("🔴 Faible portée après 5 h", platform_app.telegram_reel_status(99, 100, 5))
        self.assertIn("2 derniers Reels", platform_app.telegram_reel_status(99, 99, 5, 5))
        self.assertIn("🟢 Correct", platform_app.telegram_reel_status(100, 99, 5))
        self.assertIn("🟢 Correct", platform_app.telegram_reel_status(1000, 1200, 5))
        self.assertIn("🔵 Forte audience", platform_app.telegram_reel_status(1001, 1000, 5))
        self.assertIn("⚪ Vues indisponibles", platform_app.telegram_reel_status(None, 50, 5))

    def test_next_slot_test_label_uses_upcoming_paris_date(self):
        slot = {"weekday": 3, "slot_start": 18, "time_window": "18:00–20:00"}
        now = datetime(2026, 12, 5, 19, 19, tzinfo=timezone.utc)

        self.assertEqual(
            platform_app.next_slot_test_label(slot, now),
            "Jeudi 10/12 · 18h–20h",
        )

    def test_gemini_daily_task_response_is_parsed_and_bounded(self):
        tasks = [
            {"title": f"Action {index}", "instruction": f"Réalise l’action {index} aujourd’hui."}
            for index in range(1, platform_app.DAILY_COACHING_TASK_COUNT + 1)
        ]
        response = Mock()
        response.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": json.dumps({"tasks": tasks}, ensure_ascii=False)}]}}
            ]
        }
        with (
            patch.object(platform_app, "gemini_api_key", return_value="test-key"),
            patch.object(platform_app.requests, "post", return_value=response) as request,
        ):
            result = platform_app.generate_gemini_daily_tasks(
                {"followers_count": 120, "latest_reel_views": 42, "latest_reel_age_hours": 6},
                [],
            )

        self.assertEqual(result, tasks)
        prompt = request.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertNotIn("username", prompt)
        self.assertIn("exactement cinq tâches", prompt)

    def test_accounts_dashboard_shows_reel_age_and_latest_carousel_views(self):
        va_id = self.add_va("VA", "compte_va")
        now = datetime.now(timezone.utc)
        reel_published_at = now - timedelta(hours=5)
        carousel_published_at = now - timedelta(days=4)
        with platform_app.database() as connection:
            connection.executemany(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, permalink, published_at, view_count, synced_at)
                VALUES ('va', ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        va_id,
                        "alert-reel",
                        "clips",
                        "https://www.instagram.com/reel/alert-reel/",
                        reel_published_at.isoformat(),
                        99,
                        now.isoformat(),
                    ),
                    (
                        va_id,
                        "latest-carousel",
                        "carousel",
                        "https://www.instagram.com/p/latest-carousel/",
                        carousel_published_at.isoformat(),
                        456,
                        now.isoformat(),
                    ),
                ],
            )

        page = self.client.get("/?view=accounts")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Publié le".encode("utf-8"), page.data)
        self.assertIn("Faible portée après 5 h".encode("utf-8"), page.data)
        self.assertIn(b"99 vues", page.data)
        self.assertIn(b"456 vues publiques", page.data)

    def test_daily_ai_tasks_are_generated_once_and_can_be_completed_from_dashboard(self):
        va_id = self.add_va("VA débutante", "va_debutante")
        tasks = [
            {"title": f"Action {index}", "instruction": f"Réalise l’action simple numéro {index}."}
            for index in range(1, platform_app.DAILY_COACHING_TASK_COUNT + 1)
        ]
        with platform_app.database() as connection:
            connection.execute(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                VALUES ('va', ?, 'new-reel', 'clips', ?, 42, ?)
                """,
                (
                    va_id,
                    (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat(),
                    platform_app.utc_now(),
                ),
            )

        with (
            patch.dict(platform_app.app.config, {"TESTING": False}),
            patch.object(platform_app, "gemini_settings_state", return_value={"configured": True}),
            patch.object(platform_app, "generate_gemini_daily_tasks", return_value=tasks) as generate_tasks,
            patch.dict(os.environ, {"GEMINI_API_KEY": ""}),
        ):
            report = platform_app.build_telegram_report(va_account_id=va_id)
            second_report = platform_app.build_telegram_report(va_account_id=va_id)

        self.assertNotIn("Action 1", report)
        self.assertNotIn("Action 5", second_report)
        generate_tasks.assert_called_once()
        with platform_app.database() as connection:
            saved_tasks = connection.execute(
                """
                SELECT id, source, completed FROM daily_coaching_tasks
                WHERE va_account_id=? ORDER BY task_order
                """,
                (va_id,),
            ).fetchall()
        self.assertEqual(len(saved_tasks), 5)
        self.assertEqual({task["source"] for task in saved_tasks}, {"gemini"})

        page = self.client.get("/?view=recommendations")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Action 1", page.data)
        response = self.client.post(f"/daily-tasks/{saved_tasks[0]['id']}/toggle")
        self.assertEqual(response.status_code, 302)
        with platform_app.database() as connection:
            completed = connection.execute(
                "SELECT completed FROM daily_coaching_tasks WHERE id=?",
                (saved_tasks[0]["id"],),
            ).fetchone()["completed"]
        self.assertEqual(completed, 1)

    def test_daily_coaching_plan_is_generated_without_telegram_configuration(self):
        va_id = self.add_va("VA", "compte_va")
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            platform_app.ensure_daily_coaching_for_all_vas()

        with platform_app.database() as connection:
            tasks = connection.execute(
                """
                SELECT source FROM daily_coaching_tasks
                WHERE va_account_id=? AND task_date=?
                """,
                (va_id, datetime.now(platform_app.FRENCH_TIMEZONE).date().isoformat()),
            ).fetchall()
        self.assertEqual(len(tasks), platform_app.DAILY_COACHING_TASK_COUNT)
        self.assertEqual({task["source"] for task in tasks}, {"rules"})

    def test_fallback_daily_tasks_follow_beginner_coaching_order(self):
        tasks = platform_app.build_fallback_daily_tasks(
            {"latest_reel_views": 1200, "latest_reel_age_hours": 6},
            [],
        )

        self.assertEqual(
            [task["title"] for task in tasks],
            [
                "Note la performance du dernier Reel",
                "Prépare un contenu facile à comprendre",
                "Observe un exemple de ta niche",
                "Prépare un prochain test",
                "Tiens un suivi simple",
            ],
        )

    def test_va_report_recommends_carousel_slots_from_separate_engagement_metrics(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        now = datetime.now(timezone.utc)
        with platform_app.database() as connection:
            connection.execute(
                """
                INSERT INTO follow_states (va_account_id, niche_profile_id, state, updated_at)
                VALUES (?, ?, 'following', ?)
                """,
                (va_id, profile_id, now.isoformat()),
            )
            for index, (likes, comments) in enumerate(((30, 2), (60, 3), (90, 4))):
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at,
                         like_count, comments_count, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'carousel', ?, ?, ?, NULL, ?)
                    """,
                    (
                        profile_id,
                        f"carousel-{index}",
                        (now - timedelta(days=7 * index)).isoformat(),
                        likes,
                        comments,
                        now.isoformat(),
                    ),
                )

        with patch.object(platform_app, "generate_gemini_niche_recommendation") as recommendation:
            report = platform_app.build_telegram_report(va_account_id=va_id)

        self.assertNotIn("Carrousels · engagement (likes/commentaires, pas des vues)", report)
        self.assertNotIn("Mode · 60 likes moy.", report)
        recommendation.assert_not_called()

    def test_va_report_uses_available_niches_when_none_are_marked_followed(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        now = datetime.now(timezone.utc)
        with platform_app.database() as connection:
            connection.execute(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                VALUES ('va', ?, 'va-reel', 'clips', ?, 1500, ?)
                """,
                (va_id, now.isoformat(), now.isoformat()),
            )
            for index, (views, likes, comments) in enumerate(
                ((1000, 10, 1), (2000, 20, 2), (3000, 30, 3))
            ):
                published_at = now - timedelta(days=7 * index)
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at,
                         view_count, like_count, comments_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, ?, NULL, NULL, ?)
                    """,
                    (
                        profile_id,
                        f"niche-reel-{index}",
                        published_at.isoformat(),
                        views,
                        now.isoformat(),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at,
                         view_count, like_count, comments_count, synced_at)
                    VALUES ('niche', ?, ?, 'carousel', ?, NULL, ?, ?, ?)
                    """,
                    (
                        profile_id,
                        f"niche-carousel-{index}",
                        published_at.isoformat(),
                        likes,
                        comments,
                        now.isoformat(),
                    ),
                )

        with patch.object(platform_app, "generate_gemini_niche_recommendation") as recommendation:
            report = platform_app.build_telegram_report(va_account_id=va_id)

        self.assertNotIn("Aucune niche suivie n’est sélectionnée", report)
        self.assertIn("📍 Mode", report)
        self.assertNotIn("2 000 vues moyennes", report)
        self.assertNotIn("20 likes moy.", report)
        recommendation.assert_not_called()

    def test_gemini_recommendation_sends_aggregated_paris_slot_data(self):
        response = Mock()
        response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "• Teste mardi 18:00–20:00."}]}}],
        }
        insights = [
            {
                "niche_name": "Mode",
                "post_count": 8,
                "slots": [
                    {
                        "weekday_name": "Mardi",
                        "time_window": "18:00–20:00",
                        "average_views": 2400,
                        "sample_count": 4,
                    },
                ],
            },
        ]
        carousel_insights = [
            {
                "niche_name": "Mode",
                "carousel_count": 5,
                "slots": [
                    {
                        "weekday_name": "Mardi",
                        "time_window": "18:00–20:00",
                        "average_likes": 80,
                        "average_comments": 5,
                        "average_interactions": 85,
                        "sample_count": 3,
                    },
                ],
            },
        ]
        with patch.object(platform_app, "gemini_api_key", return_value="secret-gemini-key"):
            with patch.object(platform_app.requests, "post", return_value=response) as post:
                recommendation = platform_app.generate_gemini_niche_recommendation(
                    insights,
                    carousel_insights,
                    {
                        "reel_count": 4,
                        "age_comparable_reel_count": 3,
                        "median_views": 2400,
                        "median_views_per_follower_percent": 120.0,
                    },
                )

        self.assertEqual(recommendation, "• Teste mardi 18:00–20:00.")
        self.assertEqual(
            post.call_args.args[0],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent",
        )
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "secret-gemini-key")
        prompt = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("Europe/Paris", prompt)
        self.assertIn('"average_views": 2400', prompt)
        self.assertIn('"average_likes": 80', prompt)
        self.assertIn('"median_views_per_follower_percent": 120.0', prompt)
        self.assertIn("les likes/commentaires ne sont jamais des vues", prompt)
        self.assertIn("aucun champ technique", prompt)
        self.assertNotIn("va_alice", prompt)

    def test_gemini_recommendation_rejects_technical_fragments(self):
        response = Mock()
        response.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "* Slot 1 (Views): Mardi 20:00–"}]}}],
        }
        insights = [
            {
                "niche_name": "Mode",
                "post_count": 3,
                "slots": [
                    {
                        "weekday_name": "Mardi",
                        "time_window": "20:00–22:00",
                        "average_views": 2400,
                        "sample_count": 3,
                    },
                ],
            },
        ]
        with (
            patch.object(platform_app, "gemini_api_key", return_value="secret-gemini-key"),
            patch.object(platform_app.requests, "post", return_value=response),
            self.assertRaisesRegex(RuntimeError, "format incomplet ou technique"),
        ):
            platform_app.generate_gemini_niche_recommendation(insights)

    def test_gemini_api_key_is_encrypted_and_never_rendered(self):
        key = Fernet.generate_key().decode("ascii")
        api_key = "gemini-test-secret"
        with patch.dict(os.environ, {"SESSION_ENCRYPTION_KEY": key}):
            response = self.client.post("/settings/gemini", data={"api_key": api_key})
            self.assertEqual(response.status_code, 302)
            with platform_app.database() as connection:
                setting = connection.execute("SELECT * FROM gemini_settings WHERE id=1").fetchone()
            self.assertNotIn(api_key.encode("utf-8"), setting["encrypted_api_key"])
            self.assertEqual(
                Fernet(key.encode("ascii")).decrypt(setting["encrypted_api_key"]).decode("utf-8"),
                api_key,
            )
            management = self.client.get("/?view=management")

        self.assertIn(b"Coaching Gemini", management.data)
        self.assertNotIn(api_key.encode("utf-8"), management.data)

    def test_telegram_report_lists_top_niche_slots_without_repeating_them_per_va_reel(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        va_time = datetime.now(platform_app.FRENCH_TIMEZONE) - timedelta(hours=12)
        va_time = va_time.replace(minute=20, second=0, microsecond=0)

        with platform_app.database() as connection:
            for index in range(2):
                published_at = va_time - timedelta(days=3, hours=2 * index)
                post_id = connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('va', ?, ?, 'clips', ?, ?, ?)
                    """,
                    (
                        va_id,
                        f"va-reel-{index}",
                        published_at.astimezone(timezone.utc).isoformat(),
                        900 + 100 * index,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                ).lastrowid
                platform_app.save_post_metric_snapshot(
                    connection,
                    post_id,
                    published_at + timedelta(hours=platform_app.COMPARABLE_POST_AGE_HOURS),
                    1000,
                    900 + 100 * index,
                    20,
                    2,
                )
            for index, views in enumerate((1000, 1200, 800)):
                niche_time = va_time - timedelta(days=3 + 7 * index)
                post_id = connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, ?, ?)
                    """,
                    (
                        profile_id,
                        f"benchmark-{index}",
                        niche_time.astimezone(timezone.utc).isoformat(),
                        views,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                ).lastrowid
                platform_app.save_post_metric_snapshot(
                    connection,
                    post_id,
                    niche_time + timedelta(hours=platform_app.COMPARABLE_POST_AGE_HOURS),
                    1000,
                    views,
                    20,
                    2,
                )
            for index, views in enumerate((3000, 3500, 4000)):
                niche_time = va_time - timedelta(hours=6, days=3 + 7 * index)
                post_id = connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, ?, ?)
                    """,
                    (
                        profile_id,
                        f"second-slot-{index}",
                        niche_time.astimezone(timezone.utc).isoformat(),
                        views,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                ).lastrowid
                platform_app.save_post_metric_snapshot(
                    connection,
                    post_id,
                    niche_time + timedelta(hours=platform_app.COMPARABLE_POST_AGE_HOURS),
                    3000,
                    views,
                    20,
                    2,
                )

        with patch.object(platform_app, "generate_gemini_niche_recommendation") as recommendation:
            report = platform_app.build_telegram_report(va_account_id=va_id)
        first_niche_slot_time = va_time - timedelta(days=3)
        slot_start = (
            first_niche_slot_time.hour // platform_app.POSTING_SLOT_HOURS
        ) * platform_app.POSTING_SLOT_HOURS
        expected_slot = f"{slot_start:02d}h–{slot_start + platform_app.POSTING_SLOT_HOURS:02d}h"
        second_slot_time = first_niche_slot_time - timedelta(hours=6)
        second_slot_start = (
            second_slot_time.hour // platform_app.POSTING_SLOT_HOURS
        ) * platform_app.POSTING_SLOT_HOURS
        expected_second_slot = (
            f"{second_slot_start:02d}h–{second_slot_start + platform_app.POSTING_SLOT_HOURS:02d}h"
        )
        self.assertIn("⏰ HORAIRES À TESTER · HEURE DE PARIS", report)
        self.assertIn(expected_slot, report)
        self.assertIn(expected_second_slot, report)
        self.assertIn("- ⏰ Reel précédent : 1 000 vues", report)
        self.assertEqual(report.count("⭐"), 5)
        self.assertNotIn("ratio médian vues/abonnés", report)
        self.assertIn("Premier test conseillé", report)
        self.assertIn("HEURE DE PARIS", report)
        recommendation.assert_not_called()

    def test_telegram_sender_uses_configured_chat_and_splits_long_reports(self):
        long_message = "x" * (platform_app.TELEGRAM_MESSAGE_LIMIT * 2 + 17)
        chunks = platform_app.split_telegram_message(long_message)
        self.assertEqual("".join(chunks), long_message)
        self.assertTrue(all(len(chunk) <= platform_app.TELEGRAM_MESSAGE_LIMIT for chunk in chunks))
        formatted_message = platform_app.format_telegram_html(
            "🛰️ Vigie Niche · 05/12/2026\n👤 VA <admin> & Co (@va_admin)\n"
            "🔗 Lien : https://www.instagram.com/va_admin/"
        )
        self.assertIn("<b>🛰️ Vigie Niche · 05/12/2026</b>", formatted_message)
        self.assertIn("&lt;admin&gt; &amp; Co", formatted_message)
        self.assertIn(
            '<a href="https://www.instagram.com/va_admin/">Ouvrir le compte Instagram ici</a>',
            formatted_message,
        )

        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "12345"},
        ):
            response = Mock()
            response.json.return_value = {"ok": True}
            with patch.object(platform_app.requests, "post", return_value=response) as post:
                sent_messages = platform_app.send_telegram_report()

        self.assertEqual(sent_messages, 1)
        self.assertEqual(post.call_args.kwargs["json"]["chat_id"], "12345")
        self.assertEqual(post.call_args.kwargs["json"]["parse_mode"], "HTML")
        self.assertIn("<b>📊 RAPPORT JOURNALIER</b>", post.call_args.kwargs["json"]["text"])
        self.assertIn("/sendMessage", post.call_args.args[0])

    def test_sync_route_triggers_telegram_report(self):
        sync_result = (2, 1, [])
        with (
            patch.object(platform_app, "sync_all", return_value=sync_result),
            patch.object(platform_app, "send_telegram_report", return_value=1) as send_report,
        ):
            response = self.client.post("/sync")

        self.assertEqual(response.status_code, 302)
        send_report.assert_called_once_with(sync_result)

    def test_daily_sync_settings_run_all_accounts_once_per_paris_day(self):
        self.assertFalse(platform_app.daily_sync_settings_state()["enabled"])
        self.client.post(
            "/settings/daily-sync",
            data={"enabled": "1", "sync_time": "06:45"},
        )
        self.assertEqual(platform_app.daily_sync_settings_state()["sync_time"], "06:45")

        paris_morning = datetime(2026, 12, 5, 5, 45, tzinfo=timezone.utc)
        sync_result = (3, 5, [])
        with (
            patch.object(platform_app, "sync_all", return_value=sync_result) as sync,
            patch.object(platform_app, "send_telegram_report", return_value=1) as send_report,
        ):
            self.assertTrue(platform_app.run_daily_sync_if_due(paris_morning))
            self.assertFalse(
                platform_app.run_daily_sync_if_due(paris_morning + timedelta(minutes=15))
            )
            self.assertTrue(
                platform_app.run_daily_sync_if_due(paris_morning + timedelta(days=1))
            )

        self.assertEqual(sync.call_count, 2)
        self.assertEqual(send_report.call_count, 2)
        settings = platform_app.daily_sync_settings_state()
        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["last_run_status"], "success")
        self.assertIn("3 profil(s) synchronisé(s)", settings["last_run_message"])
        self.assertEqual(settings["last_run_display"], "06 Décembre 2026 à 06:45")

    def test_sync_all_workspaces_only_runs_enabled_daily_schedules(self):
        with patch.object(platform_app, "sync_all") as sync:
            result = platform_app.sync_all_workspaces_and_report()

        self.assertEqual(result, (0, 0, []))
        sync.assert_not_called()

    def test_daily_sync_settings_reject_invalid_time(self):
        response = self.client.post(
            "/settings/daily-sync",
            data={"enabled": "1", "sync_time": "24:00"},
        )

        self.assertEqual(response.status_code, 302)
        settings = platform_app.daily_sync_settings_state()
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["sync_time"], "08:00")

    def test_dashboard_summarizes_site_data_and_shows_both_va_trends(self):
        first_va_id = self.add_va("VA 1", "compte_va_1")
        second_va_id = self.add_va("VA 2", "compte_va_2")
        self.add_va("VA sans stats", "compte_va_sans_stats")
        self.add_profile()
        today = datetime.now(timezone.utc).date()
        yesterday = today - timedelta(days=1)

        with platform_app.database() as connection:
            for va_id, previous_values, latest_values in (
                (first_va_id, (100, 10), (110, 11)),
                (second_va_id, (200, 20), (225, 21)),
            ):
                for snapshot_day, values in ((yesterday, previous_values), (today, latest_values)):
                    connection.execute(
                        """
                        INSERT INTO account_snapshots
                            (va_account_id, followers_count, media_count, synced_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            va_id,
                            values[0],
                            values[1],
                            f"{snapshot_day.isoformat()}T12:00:00+00:00",
                        ),
                    )

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"335", dashboard.data)
        self.assertIn(b"32", dashboard.data)
        self.assertIn(b"followers-chart-title", dashboard.data)
        self.assertIn(b"publications-chart-title", dashboard.data)
        self.assertEqual(dashboard.data.count(b'class="activity-chart"'), 2)
        self.assertEqual(dashboard.data.count(b'class="chart-line"'), 4)
        ranking = dashboard.data.split(b'class="ranking-list"', 1)[1].split(b"</ol>", 1)[0]
        self.assertLess(ranking.index(b"VA 2"), ranking.index(b"VA 1"))
        self.assertNotIn(b"VA sans stats", ranking)
        self.assertNotIn(b"Nom de la VA", dashboard.data)
        self.assertIn(b"Nom de la VA", self.client.get("/?view=accounts").data)

    def test_va_observation_flags_only_recent_reels_below_100_views(self):
        va_id = self.add_va("VA", "compte_va")
        now = datetime.now(timezone.utc)
        posts = (
            ("recent-low", "clips", now - timedelta(days=2), 45),
            ("recent-threshold", "reel", now - timedelta(days=1), 100),
            ("recent-unknown", "clips", now, None),
            ("old-low", "clips", now - timedelta(days=4), 20),
            ("recent-photo", "photo", now, 10),
        )
        with platform_app.database() as connection:
            for media_id, media_type, published_at, view_count in posts:
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, permalink, published_at, view_count, synced_at)
                    VALUES ('va', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        va_id,
                        media_id,
                        media_type,
                        f"https://www.instagram.com/reel/{media_id}/",
                        published_at.isoformat(),
                        view_count,
                        platform_app.utc_now(),
                    ),
                )

        page = self.client.get("/?view=accounts")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"3 derniers jours", page.data)
        self.assertIn(b"recent-low", page.data)
        self.assertIn(b"recent-threshold", page.data)
        self.assertIn(b"recent-unknown", page.data)
        self.assertNotIn(b"old-low", page.data)
        self.assertNotIn(b"recent-photo", page.data)
        self.assertIn("Signal à vérifier".encode("utf-8"), page.data)
        self.assertEqual(page.data.count(b'class="reach-alert"'), 1)

    def test_posting_time_insights_use_paris_time_and_require_three_reels(self):
        profile_id = self.add_profile()
        published_reels = [
            ("winter-reel", "2025-01-06T16:30:00+00:00", 500),
            ("summer-reel", "2025-07-07T15:30:00+00:00", 300),
            ("spring-reel", "2025-03-31T15:30:00+00:00", 700),
            ("single-high-reel", "2025-01-07T10:15:00+00:00", 10000),
        ]
        with platform_app.database() as connection:
            for media_id, published_at, view_count in published_reels:
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, ?, ?)
                    """,
                    (profile_id, media_id, published_at, view_count, platform_app.utc_now()),
                )
            niches = connection.execute("SELECT * FROM niches ORDER BY name").fetchall()
            posts = connection.execute(
                """
                SELECT profile.niche_id, p.published_at, p.view_count,
                    1000 AS followers_count, 1 AS age_comparable
                FROM recent_posts p
                JOIN niche_profiles profile ON profile.id=p.owner_id
                WHERE p.owner_type='niche'
                """
            ).fetchall()

        insights = platform_app.build_posting_time_insights(niches, posts)
        self.assertEqual(len(insights[0]["slots"]), 1)
        slot = insights[0]["slots"][0]
        self.assertEqual(
            (slot["weekday_name"], slot["time_window"], slot["average_views"], slot["sample_count"]),
            ("Lundi", "16:00–18:00", 500, 3),
        )
        self.assertEqual(slot["median_views_per_follower_percent"], 50.0)
        self.assertTrue(slot["reliable"])

        recent_time = datetime.now(platform_app.FRENCH_TIMEZONE).replace(
            hour=16,
            minute=30,
            second=0,
            microsecond=0,
        )
        recent_time -= timedelta(days=recent_time.weekday())
        with platform_app.database() as connection:
            for index, view_count in enumerate((300, 500, 700)):
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, ?, ?)
                    """,
                    (
                        profile_id,
                        f"recent-slot-{index}",
                        (recent_time - timedelta(days=7 * index)).astimezone(timezone.utc).isoformat(),
                        view_count,
                        platform_app.utc_now(),
                    ),
                )

        page = self.client.get("/?view=recommendations")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Créneaux observés en heure française".encode("utf-8"), page.data)
        self.assertIn("16:00–18:00".encode("utf-8"), page.data)
        self.assertIn(b"500 vues moyennes", page.data)
        self.assertIn("Piste provisoire".encode("utf-8"), page.data)
        self.assertIn("3 publication(s) · 0 mesure(s)".encode("utf-8"), page.data)

    def test_recommendations_dashboard_shows_carousel_views_and_engagement_separately(self):
        profile_id = self.add_profile()
        now = datetime.now(timezone.utc)
        with platform_app.database() as connection:
            for index, (likes, comments) in enumerate(((10, 1), (20, 2), (30, 3))):
                published_at = now - timedelta(days=3 + 7 * index)
                post_id = connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at,
                         like_count, comments_count, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'carousel', ?, ?, ?, 600, ?)
                    """,
                    (
                        profile_id,
                        f"dashboard-carousel-{index}",
                        published_at.isoformat(),
                        likes,
                        comments,
                        now.isoformat(),
                    ),
                ).lastrowid
                platform_app.save_post_metric_snapshot(
                    connection,
                    post_id,
                    published_at + timedelta(hours=platform_app.COMPARABLE_POST_AGE_HOURS),
                    1000,
                    600,
                    likes,
                    comments,
                )

        page = self.client.get("/?view=recommendations")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"600 vues moyennes", page.data)
        self.assertIn(b"3 publication(s) ", page.data)
        self.assertIn("ratio médian vues/abonnés 60 %".encode("utf-8"), page.data)
        self.assertIn("Tendance observée à environ 48 h".encode("utf-8"), page.data)
        self.assertIn("Carrousels — engagement (likes/commentaires, pas des vues)".encode("utf-8"), page.data)
        self.assertIn(b"20 likes moyens", page.data)
        self.assertIn(b"2 commentaires moyens", page.data)
        self.assertIn(b"3 carrousels", page.data)

    def test_recommendations_group_profiles_and_render_account_and_post_buttons(self):
        self.add_va("VA", "compte_va")
        mode_profile_id = self.add_profile()
        self.client.post("/niches", data={"name": "Cuisine"})
        with platform_app.database() as connection:
            cuisine_id = connection.execute("SELECT id FROM niches WHERE name='Cuisine'").fetchone()["id"]
        response = self.client.post(
            "/profiles",
            data={"niche_id": cuisine_id, "username": "compte_cuisine"},
        )
        self.assertEqual(response.status_code, 302)

        with platform_app.database() as connection:
            connection.execute(
                """
                INSERT INTO recent_posts
                    (owner_type, owner_id, media_id, media_type, permalink, published_at, view_count, synced_at)
                VALUES ('niche', ?, 'demo-post', 'Reel', ?, ?, 250, ?)
                """,
                (
                    mode_profile_id,
                    "https://www.instagram.com/reel/demo-post/",
                    platform_app.utc_now(),
                    platform_app.utc_now(),
                ),
            )

        page = self.client.get("/?view=recommendations")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.data.count(b'class="niche-group"'), 2)
        self.assertEqual(page.data.count(b'class="profile-card"'), 2)
        self.assertIn(b'href="https://www.instagram.com/compte_mode/"', page.data)
        self.assertIn(b'class="button button-small profile-account-link"', page.data)
        self.assertIn(b'href="https://www.instagram.com/reel/demo-post/"', page.data)
        self.assertIn(b'class="button button-small post-link"', page.data)
        self.assertIn(b"Voir le post", page.data)

    def test_management_view_and_edit_routes(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        self.client.post("/niches", data={"name": "Lifestyle"})
        with platform_app.database() as connection:
            mode_id = connection.execute("SELECT id FROM niches WHERE name='Mode'").fetchone()["id"]
            lifestyle_id = connection.execute("SELECT id FROM niches WHERE name='Lifestyle'").fetchone()["id"]
            connection.execute(
                """
                INSERT INTO account_snapshots
                    (va_account_id, followers_count, media_count, synced_at)
                VALUES (?, 120, 8, ?)
                """,
                (va_id, platform_app.utc_now()),
            )
            connection.execute(
                """
                INSERT INTO profile_snapshots
                    (niche_profile_id, followers_count, media_count, synced_at)
                VALUES (?, 450, 12, ?)
                """,
                (profile_id, platform_app.utc_now()),
            )

        management = self.client.get("/?view=management")
        self.assertEqual(management.status_code, 200)
        self.assertIn(b"Connexion Instagram", management.data)
        self.assertIn(b"Gestion des comptes VA", management.data)
        self.assertIn(b"Gestion des niches", management.data)
        self.assertIn(b"Gestion des profils surveill", management.data)
        self.assertIn(b"Synchronisation quotidienne", management.data)
        self.assertIn(b'action="/settings/daily-sync"', management.data)
        self.assertIn(b"Bot Telegram", management.data)
        self.assertIn(b'action="/settings/telegram"', management.data)
        self.assertIn(b'action="/settings/telegram/chat-ids"', management.data)
        self.assertIn(b'action="/vas/1/edit"', management.data)
        self.assertIn(b'action="/niches/1/delete"', management.data)
        self.assertIn(b'action="/profiles/1/edit"', management.data)
        self.assertIn(b"Cette action est irr\xc3\xa9versible", management.data)

        self.client.post(
            f"/vas/{va_id}/edit",
            data={"va_name": "VA modifiée", "username": "@nouveau_compte"},
        )
        self.client.post(
            f"/niches/{mode_id}/edit",
            data={"name": "Mode française"},
        )
        self.client.post(
            f"/profiles/{profile_id}/edit",
            data={"username": "@profil_modifie", "niche_id": lifestyle_id},
        )

        with platform_app.database() as connection:
            account = connection.execute("SELECT * FROM va_accounts WHERE id=?", (va_id,)).fetchone()
            profile = connection.execute(
                "SELECT * FROM niche_profiles WHERE id=?",
                (profile_id,),
            ).fetchone()
            account_history_count = connection.execute(
                "SELECT COUNT(*) AS count FROM account_snapshots WHERE va_account_id=?",
                (va_id,),
            ).fetchone()["count"]
            profile_history_count = connection.execute(
                "SELECT COUNT(*) AS count FROM profile_snapshots WHERE niche_profile_id=?",
                (profile_id,),
            ).fetchone()["count"]
        self.assertEqual((account["va_name"], account["expected_username"]), ("VA modifiée", "nouveau_compte"))
        self.assertEqual((profile["username"], profile["niche_id"]), ("profil_modifie", lifestyle_id))
        self.assertEqual(account_history_count, 1)
        self.assertEqual(profile_history_count, 1)
        self.assertNotEqual(mode_id, lifestyle_id)

    def test_model_groups_allow_multiple_vas_and_reuse_vas(self):
        first_va_id = self.add_va("VA 1", "va_1")
        second_va_id = self.add_va("VA 2", "va_2")
        self.client.post("/models", data={"model_name": "Modèle Alice", "username": "@alice_modele"})
        self.client.post("/models", data={"model_name": "Modèle Bob", "username": "bob_modele"})
        with platform_app.database() as connection:
            alice_id = connection.execute("SELECT id FROM models WHERE username='alice_modele'").fetchone()["id"]
            bob_id = connection.execute("SELECT id FROM models WHERE username='bob_modele'").fetchone()["id"]

        self.client.post(
            f"/models/{alice_id}/vas",
            data={"va_ids": [str(first_va_id), str(second_va_id)]},
        )
        self.client.post(
            f"/models/{bob_id}/vas",
            data={"va_ids": [str(first_va_id)]},
        )

        with platform_app.database() as connection:
            assignments = connection.execute(
                "SELECT model_id, va_account_id FROM model_va_assignments ORDER BY model_id, va_account_id"
            ).fetchall()
        self.assertEqual(
            [(row["model_id"], row["va_account_id"]) for row in assignments],
            [(alice_id, first_va_id), (alice_id, second_va_id), (bob_id, first_va_id)],
        )

        self.client.post(
            f"/models/{alice_id}/vas",
            data={"va_ids": [str(first_va_id), "999999"]},
        )
        with platform_app.database() as connection:
            unchanged_assignments = connection.execute(
                "SELECT model_id, va_account_id FROM model_va_assignments ORDER BY model_id, va_account_id"
            ).fetchall()
        self.assertEqual(
            [(row["model_id"], row["va_account_id"]) for row in unchanged_assignments],
            [(alice_id, first_va_id), (alice_id, second_va_id), (bob_id, first_va_id)],
        )

        management = self.client.get("/?view=management")
        self.assertIn(b"Mod\xc3\xa8le Alice", management.data)
        self.assertIn(b"Mod\xc3\xa8le Bob", management.data)
        self.assertIn(f'action="/models/{alice_id}/vas"'.encode(), management.data)
        self.assertIn(b'name="va_ids"', management.data)
        self.assertIn(
            f'id="model-{alice_id}-va-{second_va_id}" type="checkbox" name="va_ids" value="{second_va_id}" checked'.encode(),
            management.data,
        )
        self.assertIn(
            f'id="model-{bob_id}-va-{first_va_id}" type="checkbox" name="va_ids" value="{first_va_id}" checked'.encode(),
            management.data,
        )

        self.client.post(
            f"/models/{alice_id}/edit",
            data={"model_name": "Alice actualisée", "username": "alice_actualisee"},
        )
        self.client.post(f"/models/{bob_id}/delete")
        with platform_app.database() as connection:
            remaining_models = connection.execute("SELECT name, username FROM models").fetchall()
            remaining_assignments = connection.execute(
                "SELECT model_id, va_account_id FROM model_va_assignments"
            ).fetchall()
        self.assertEqual(
            [(row["name"], row["username"]) for row in remaining_models],
            [("Alice actualisée", "alice_actualisee")],
        )
        self.assertEqual(
            [(row["model_id"], row["va_account_id"]) for row in remaining_assignments],
            [(alice_id, first_va_id), (alice_id, second_va_id)],
        )

    def test_telegram_reports_route_to_va_threads_and_only_include_followed_niches(self):
        first_va_id = self.add_va("VA Alice", "va_alice")
        second_va_id = self.add_va("VA Bob", "va_bob")
        mode_profile_id = self.add_profile()
        self.client.post("/niches", data={"name": "Cuisine"})
        with platform_app.database() as connection:
            cuisine_id = connection.execute(
                "SELECT id FROM niches WHERE name='Cuisine'"
            ).fetchone()["id"]
            cuisine_profile_id = connection.execute(
                """
                INSERT INTO niche_profiles (niche_id, username, created_at)
                VALUES (?, 'cuisine_profile', ?)
                """,
                (cuisine_id, platform_app.utc_now()),
            ).lastrowid

        self.client.post("/models", data={"model_name": "Dossier commun", "username": "dossier_commun"})
        with platform_app.database() as connection:
            model_id = connection.execute(
                "SELECT id FROM models WHERE username='dossier_commun'"
            ).fetchone()["id"]
        self.client.post(
            f"/models/{model_id}/telegram",
            data={"telegram_chat_id": "-100123456789"},
        )
        self.client.post(
            f"/models/{model_id}/vas",
            data={
                "va_ids": [str(first_va_id), str(second_va_id)],
                f"telegram_username_{first_va_id}": "@alice_va",
                f"telegram_thread_id_{first_va_id}": "123",
                f"telegram_username_{second_va_id}": "bob_va",
                f"telegram_thread_id_{second_va_id}": "456",
            },
        )

        now = datetime.now(timezone.utc)
        with platform_app.database() as connection:
            for va_id, profile_id in (
                (first_va_id, mode_profile_id),
                (second_va_id, cuisine_profile_id),
            ):
                connection.execute(
                    """
                    INSERT INTO follow_states
                        (va_account_id, niche_profile_id, state, updated_at)
                    VALUES (?, ?, 'following', ?)
                    """,
                    (va_id, profile_id, now.isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('va', ?, ?, 'clips', ?, 500, ?)
                    """,
                    (
                        va_id,
                        f"va-reel-{va_id}",
                        now.isoformat(),
                        now.isoformat(),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO recent_posts
                        (owner_type, owner_id, media_id, media_type, published_at, view_count, synced_at)
                    VALUES ('niche', ?, ?, 'clips', ?, 1000, ?)
                    """,
                    (
                        profile_id,
                        f"niche-reel-{profile_id}",
                        now.isoformat(),
                        now.isoformat(),
                    ),
                )

        telegram_response = Mock()
        telegram_response.json.return_value = {"ok": True}
        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token", "GEMINI_API_KEY": ""}),
            patch.object(platform_app.requests, "post", return_value=telegram_response) as post,
        ):
            sent_messages = platform_app.send_telegram_report()

        self.assertEqual(sent_messages, 2)
        self.assertEqual(post.call_count, 2)
        messages_by_thread = {
            call.kwargs["json"]["message_thread_id"]: call.kwargs["json"]
            for call in post.call_args_list
        }
        self.assertEqual(set(messages_by_thread), {123, 456})
        for payload in messages_by_thread.values():
            self.assertEqual(payload["chat_id"], "-100123456789")
        self.assertIn("@alice_va", messages_by_thread[123]["text"])
        self.assertIn("📍 Mode", messages_by_thread[123]["text"])
        self.assertNotIn("Cuisine", messages_by_thread[123]["text"])
        self.assertIn("@bob_va", messages_by_thread[456]["text"])
        self.assertIn("📍 Cuisine", messages_by_thread[456]["text"])
        self.assertNotIn("Mode ·", messages_by_thread[456]["text"])

    def test_telegram_settings_are_encrypted_and_test_message_uses_saved_config(self):
        key = Fernet.generate_key().decode("ascii")
        bot_token = "123456:private-bot-token"
        with patch.dict(os.environ, {"SESSION_ENCRYPTION_KEY": key}):
            response = self.client.post(
                "/settings/telegram",
                data={"bot_token": bot_token, "chat_id": "123456789"},
            )
            self.assertEqual(response.status_code, 302)

            with platform_app.database() as connection:
                setting = connection.execute("SELECT * FROM telegram_settings WHERE id=1").fetchone()
            encrypted_token = setting["encrypted_bot_token"]
            self.assertNotIn(bot_token.encode("utf-8"), encrypted_token)
            self.assertEqual(Fernet(key.encode("ascii")).decrypt(encrypted_token).decode("utf-8"), bot_token)

            management = self.client.get("/?view=management")
            self.assertIn(b"123456789", management.data)
            self.assertNotIn(bot_token.encode("utf-8"), management.data)

            response = self.client.post(
                "/settings/telegram",
                data={"bot_token": "", "chat_id": "-100123456789"},
            )
            self.assertEqual(response.status_code, 302)
            with platform_app.database() as connection:
                updated = connection.execute("SELECT * FROM telegram_settings WHERE id=1").fetchone()
            self.assertEqual(updated["chat_id"], "-100123456789")
            self.assertEqual(updated["encrypted_bot_token"], encrypted_token)

            telegram_response = Mock()
            telegram_response.json.return_value = {"ok": True}
            with patch.object(platform_app.requests, "post", return_value=telegram_response) as post:
                response = self.client.post("/settings/telegram/test")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/sendMessage", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"]["chat_id"], "-100123456789")

    def test_telegram_chat_search_uses_form_token_without_saving_it(self):
        bot_token = "123456:temporary-token"
        telegram_response = Mock()
        telegram_response.json.return_value = {
            "ok": True,
            "result": [{"message": {"chat": {"id": 789012, "type": "private"}}}],
        }
        with patch.object(platform_app.requests, "get", return_value=telegram_response) as get_updates:
            response = self.client.post(
                "/settings/telegram/chat-ids",
                data={"bot_token": bot_token, "chat_id": ""},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"789012", response.data)
        get_updates.assert_called_once()
        with platform_app.database() as connection:
            settings_count = connection.execute("SELECT COUNT(*) FROM telegram_settings").fetchone()[0]
        self.assertEqual(settings_count, 0)

    def test_deleting_niche_removes_associated_profiles_and_data(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        with platform_app.database() as connection:
            niche_id = connection.execute(
                "SELECT niche_id FROM niche_profiles WHERE id=?",
                (profile_id,),
            ).fetchone()["niche_id"]
            now = platform_app.utc_now()
            connection.execute(
                "INSERT INTO niche_hashtags (niche_id, hashtag, created_at) VALUES (?, 'mode', ?)",
                (niche_id, now),
            )
            connection.execute(
                """
                INSERT INTO discovered_profiles (niche_id, username, first_seen_at, last_seen_at)
                VALUES (?, 'emerging_creator', ?, ?)
                """,
                (niche_id, now, now),
            )
            discovered_id = connection.execute(
                "SELECT id FROM discovered_profiles WHERE username='emerging_creator'"
            ).fetchone()["id"]
            connection.execute(
                """
                INSERT INTO discovered_profile_snapshots
                    (discovered_profile_id, followers_count, synced_at)
                VALUES (?, 1000, ?)
                """,
                (discovered_id, now),
            )
            connection.execute(
                """
                INSERT INTO discovered_reels
                    (discovered_profile_id, media_id, permalink, published_at, view_count, synced_at)
                VALUES (?, 'emerging-reel', 'https://www.instagram.com/reel/emerging-reel/', ?, 2000, ?)
                """,
                (discovered_id, now, now),
            )
            connection.execute(
                """
                INSERT INTO profile_snapshots
                    (niche_profile_id, followers_count, media_count, synced_at)
                VALUES (?, 450, 12, ?)
                """,
                (profile_id, now),
            )
            connection.execute(
                "INSERT INTO follow_states VALUES (?, ?, 'following', ?)",
                (va_id, profile_id, now),
            )
            connection.execute(
                """
                INSERT INTO recent_posts (owner_type, owner_id, media_id, permalink, synced_at)
                VALUES ('niche', ?, 'niche-post', 'https://www.instagram.com/reel/demo/', ?)
                """,
                (profile_id, now),
            )
            connection.execute(
                """
                INSERT INTO account_snapshots
                    (va_account_id, followers_count, media_count, synced_at)
                VALUES (?, 120, 8, ?)
                """,
                (va_id, now),
            )

        response = self.client.post(f"/niches/{niche_id}/delete")
        self.assertEqual(response.status_code, 302)
        with platform_app.database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM niches").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM niche_profiles").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM profile_snapshots").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM follow_states").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM recent_posts WHERE owner_type='niche'").fetchone()[0],
                0,
            )
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM niche_hashtags").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM discovered_profiles").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM discovered_profile_snapshots").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM discovered_reels").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM account_snapshots").fetchone()[0], 1)

    def test_deleting_profile_and_va_removes_their_local_data(self):
        va_id = self.add_va("VA", "compte_va")
        profile_id = self.add_profile()
        now = platform_app.utc_now()
        with platform_app.database() as connection:
            connection.execute(
                """
                INSERT INTO profile_snapshots
                    (niche_profile_id, followers_count, media_count, synced_at)
                VALUES (?, 450, 12, ?)
                """,
                (profile_id, now),
            )
            connection.execute(
                "INSERT INTO follow_states VALUES (?, ?, 'following', ?)",
                (va_id, profile_id, now),
            )
            connection.execute(
                """
                INSERT INTO recent_posts (owner_type, owner_id, media_id, permalink, synced_at)
                VALUES ('niche', ?, 'niche-post', 'https://www.instagram.com/reel/niche/', ?)
                """,
                (profile_id, now),
            )
            connection.execute(
                """
                INSERT INTO account_snapshots
                    (va_account_id, followers_count, media_count, synced_at)
                VALUES (?, 120, 8, ?)
                """,
                (va_id, now),
            )
            connection.execute(
                """
                INSERT INTO recent_posts (owner_type, owner_id, media_id, permalink, synced_at)
                VALUES ('va', ?, 'va-post', 'https://www.instagram.com/reel/va/', ?)
                """,
                (va_id, now),
            )

        self.client.post(f"/profiles/{profile_id}/delete")
        with platform_app.database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM niche_profiles").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM profile_snapshots").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM follow_states").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM recent_posts WHERE owner_type='niche'").fetchone()[0],
                0,
            )

        self.client.post(f"/vas/{va_id}/delete")
        with platform_app.database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM va_accounts").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM account_snapshots").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM follow_states").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM recent_posts WHERE owner_type='va'").fetchone()[0],
                0,
            )

    def test_dashboard_renders_empty_state(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Tableau de bord", response.data)
        self.assertIn(b'class="sidebar"', response.data)
        self.assertIn(b'href="/?view=accounts"', response.data)
        self.assertIn(b'href="/?view=recommendations"', response.data)
        self.assertIn(b'href="/?view=management"', response.data)
        self.assertIn("Profils observés".encode("utf-8"), response.data)
        self.assertIn(b'id="sync-form"', response.data)
        self.assertIn(b'class="sync-spinner"', response.data)
        self.assertIn(b'role="status" aria-live="polite"', response.data)
        self.assertIn("Synchronisation en cours…".encode("utf-8"), response.data)
        self.assertNotIn(b"Nom de la VA", response.data)

    def test_crm_tasks_and_notes_render_in_the_workspace_dashboard(self):
        va_id = self.add_va("VA CRM", "va_crm")
        task_response = self.client.post(
            "/crm/tasks",
            data={
                "title": "Préparer le prochain Reel",
                "description": "Valider l’accroche",
                "due_at": "",
                "va_account_id": str(va_id),
            },
        )
        self.assertEqual(task_response.status_code, 302)
        note_response = self.client.post(
            "/crm/notes",
            data={"target": f"va:{va_id}", "note": "Préférence: contenus courts."},
        )
        self.assertEqual(note_response.status_code, 302)

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("Préparer le prochain Reel".encode("utf-8"), dashboard.data)
        self.assertIn("Préférence: contenus courts.".encode("utf-8"), dashboard.data)


class SaaSAccessTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        platform_app.INSTANCE_DIR = root
        platform_app.DB_PATH = root / "legacy.sqlite3"
        platform_app.CONTROL_DB_PATH = root / "control.sqlite3"
        platform_app.WORKSPACES_DIR = root / "workspaces"
        platform_app.DATABASE_URL = None
        platform_app.SESSION_PATH = root / "instagram-session.enc"
        platform_app.DEFAULT_WORKSPACE_ID = None
        platform_app.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        platform_app.initialize_database()
        self.admin_client = platform_app.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_admin_invitation_creates_isolated_manager_space_and_can_revoke_access(self):
        setup_response = self.admin_client.post(
            "/setup",
            data={
                "full_name": "Administratrice",
                "email": "admin@example.test",
                "password": "secure-admin-password",
            },
        )
        self.assertEqual(setup_response.status_code, 302)
        self.assertEqual(setup_response.headers["Location"], "/admin")

        with patch.object(platform_app, "send_manager_invitation") as send_invite:
            response = self.admin_client.post(
                "/admin/managers/invite",
                data={
                    "full_name": "Manager Une",
                    "email": "manager-one@example.test",
                    "workspace_name": "Espace Manager Une",
                },
            )
        self.assertEqual(response.status_code, 302)
        send_invite.assert_called_once()
        invite_url = send_invite.call_args.args[2]
        with platform_app.control_db() as connection:
            invitation = connection.execute(
                "SELECT workspace_id FROM manager_invitations WHERE email=?",
                ("manager-one@example.test",),
            ).fetchone()
            admin_workspace_id = platform_app.DEFAULT_WORKSPACE_ID

        admin_va = self.admin_client.post(
            "/vas",
            data={"va_name": "VA Admin", "username": "va_admin"},
        )
        self.assertEqual(admin_va.status_code, 302)
        manager_client = platform_app.app.test_client()
        accept_page = manager_client.get(invite_url)
        self.assertEqual(accept_page.status_code, 200)
        accepted = manager_client.post(
            invite_url,
            data={"password": "secure-manager-password", "password_confirm": "secure-manager-password"},
        )
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(manager_client.get(invite_url).status_code, 410)

        manager_dashboard = manager_client.get("/")
        self.assertEqual(manager_dashboard.status_code, 200)
        self.assertNotIn(b"VA Admin", manager_dashboard.data)
        self.assertEqual(manager_client.get("/admin").status_code, 403)
        manager_client.post("/vas", data={"va_name": "VA Manager", "username": "va_manager"})

        with platform_app.control_db() as connection:
            manager_user = connection.execute(
                "SELECT id FROM users WHERE email=?",
                ("manager-one@example.test",),
            ).fetchone()
        self.admin_client.post(
            f"/admin/workspaces/{invitation['workspace_id']}/open",
        )
        opened_dashboard = self.admin_client.get("/")
        self.assertIn(b"VA Manager", opened_dashboard.data)
        self.assertNotIn(b"VA Admin", opened_dashboard.data)
        self.admin_client.post(f"/admin/managers/{manager_user['id']}/toggle")
        self.assertEqual(manager_client.get("/").status_code, 302)

        with platform_app.workspace_context(admin_workspace_id):
            with platform_app.database() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM va_accounts").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
