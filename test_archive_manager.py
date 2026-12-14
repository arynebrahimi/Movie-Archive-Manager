import unittest
from app import parse_folder_name, normalize_title, find_unique_exact_match

class ExactYearSafetyTests(unittest.TestCase):
    def test_same_title_different_years_remain_distinct(self):
        y1, q1, _ = parse_folder_name("Anna (2013)")
        y2, q2, _ = parse_folder_name("Anna (2019)")
        self.assertEqual(q1, q2)
        self.assertEqual(y1, 2013)
        self.assertEqual(y2, 2019)
        self.assertNotEqual(y1, y2)

    def test_brothers_years_remain_distinct(self):
        self.assertEqual(parse_folder_name("Brothers (2009)")[0], 2009)
        self.assertEqual(parse_folder_name("Brothers (2024)")[0], 2024)

    def test_tmdb_results_are_filtered_to_exact_folder_year(self):
        from app import filter_exact_year_results
        results = [
            {"id": 10, "title": "Anna", "release_date": "2013-01-01"},
            {"id": 20, "title": "Anna", "release_date": "2019-01-01"},
        ]
        self.assertEqual([x["id"] for x in filter_exact_year_results(results, 2013)], [10])
        self.assertEqual([x["id"] for x in filter_exact_year_results(results, 2019)], [20])

    def test_installment_number_removed_not_year(self):
        self.assertEqual(parse_folder_name("Annabelle (2) Creation (2017)"), (2017, "Annabelle Creation", False))

    def test_collection_without_year_is_manual(self):
        year, query, collection = parse_folder_name("James Bond Full 25 Movie Collection")
        self.assertIsNone(year)
        self.assertTrue(collection)


    def test_viewstate_is_preserved_when_icon_section_is_added(self):
        from app import merge_shell_class_info
        original = "[ViewState]\r\nMode=\r\nVid=\r\nFolderType=Generic\r\n"
        updated = merge_shell_class_info(original)
        self.assertIn("[ViewState]", updated)
        self.assertIn("FolderType=Generic", updated)
        self.assertIn("[.ShellClassInfo]", updated)
        self.assertIn("IconResource=poster.ico,0", updated)

    def test_existing_shell_section_is_updated_not_duplicated(self):
        from app import merge_shell_class_info
        original = "[.ShellClassInfo]\r\nIconResource=old.ico,0\r\n[ViewState]\r\nFolderType=Generic\r\n"
        updated = merge_shell_class_info(original)
        self.assertEqual(updated.count("[.ShellClassInfo]"), 1)
        self.assertIn("IconResource=poster.ico,0", updated)
        self.assertIn("[ViewState]", updated)


    def test_strong_vote_lead_resolves_same_title_same_year(self):
        from app import find_best_exact_match
        candidates = [
            {"id": 101, "title": "Air", "original_title": "Air", "poster_path": "/air-main.jpg",
             "release_date": "2023-04-05", "vote_count": 1800, "popularity": 80.0},
            {"id": 102, "title": "Air", "original_title": "Air", "poster_path": "/air-other.jpg",
             "release_date": "2023-06-01", "vote_count": 90, "popularity": 8.0},
        ]
        match, reason = find_best_exact_match("Air", candidates)
        self.assertEqual(match["id"], 101)
        self.assertIn("strongest", reason)

    def test_close_same_year_candidates_stay_manual(self):
        from app import find_best_exact_match
        candidates = [
            {"id": 201, "title": "About Time", "original_title": "About Time", "poster_path": "/a.jpg",
             "release_date": "2013-01-01", "vote_count": 100, "popularity": 20.0},
            {"id": 202, "title": "About Time", "original_title": "About Time", "poster_path": "/b.jpg",
             "release_date": "2013-02-01", "vote_count": 90, "popularity": 18.0},
        ]
        match, reason = find_best_exact_match("About Time", candidates)
        self.assertIsNone(match)
        self.assertIn("sufficiently clear winner", reason)

    def test_different_year_candidate_is_never_selected(self):
        from app import filter_exact_year_results, find_best_exact_match
        candidates = [
            {"id": 301, "title": "Anna", "original_title": "Anna", "poster_path": "/2013.jpg",
             "release_date": "2013-01-01", "vote_count": 1000, "popularity": 80.0},
            {"id": 302, "title": "Anna", "original_title": "Anna", "poster_path": "/2019.jpg",
             "release_date": "2019-01-01", "vote_count": 9000, "popularity": 500.0},
        ]
        only_2013 = filter_exact_year_results(candidates, 2013)
        match, _reason = find_best_exact_match("Anna", only_2013)
        self.assertEqual(match["id"], 301)
        self.assertEqual((match.get("release_date") or "")[:4], "2013")


    def test_roman_numeral_and_arabic_sequel_title_normalize_equally(self):
        self.assertEqual(normalize_title("A Quiet Place Part II"), normalize_title("A Quiet Place Part 2"))

    def test_title_variants_include_arabic_sequel_form(self):
        from app import title_query_variants
        variants = title_query_variants("A Quiet Place Part II")
        self.assertIn("A Quiet Place Part 2", variants)

    def test_apply_poster_creates_and_replaces_jpg_ico_and_ini(self):
        import io
        import tempfile
        from pathlib import Path
        from PIL import Image
        from app import apply_poster_and_icon

        def make_image(color):
            buffer = io.BytesIO()
            Image.new("RGB", (240, 360), color).save(buffer, format="PNG")
            return buffer.getvalue()

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "Anna (2013)"
            folder.mkdir()
            first = apply_poster_and_icon(folder, image_bytes=make_image("red"))
            self.assertTrue((folder / "poster.jpg").is_file())
            self.assertTrue((folder / "poster.ico").is_file())
            self.assertTrue((folder / "desktop.ini").is_file())
            self.assertGreater(first["poster_bytes"], 0)
            self.assertGreater(first["icon_bytes"], 0)

            apply_poster_and_icon(folder, image_bytes=make_image("blue"))
            with Image.open(folder / "poster.jpg") as poster:
                r, g, b = poster.convert("RGB").getpixel((0, 0))
            self.assertLess(r, 20)
            self.assertLess(g, 20)
            self.assertGreater(b, 220)
            with Image.open(folder / "poster.ico") as icon:
                icon.verify()

    def test_local_image_replaces_existing_poster(self):
        import io
        import tempfile
        from pathlib import Path
        from PIL import Image
        from app import apply_poster_and_icon

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "Brothers (2009)"
            folder.mkdir()
            old = io.BytesIO()
            Image.new("RGB", (100, 150), "red").save(old, format="PNG")
            apply_poster_and_icon(folder, image_bytes=old.getvalue())

            local = Path(temp) / "manual-blue.png"
            Image.new("RGB", (100, 150), "blue").save(local, format="PNG")
            apply_poster_and_icon(folder, local_image_path=local)

            with Image.open(folder / "poster.jpg") as poster:
                r, g, b = poster.convert("RGB").getpixel((0, 0))
            self.assertLess(r, 20)
            self.assertLess(g, 20)
            self.assertGreater(b, 220)

    def test_force_icon_rebuilds_corrupt_existing_icon(self):
        import io
        import tempfile
        from pathlib import Path
        from PIL import Image
        from app import apply_poster_and_icon

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "Air (2023)"
            folder.mkdir()
            buffer = io.BytesIO()
            Image.new("RGB", (100, 150), "green").save(buffer, format="PNG")
            apply_poster_and_icon(folder, image_bytes=buffer.getvalue())
            (folder / "poster.ico").write_bytes(b"not-an-icon")
            apply_poster_and_icon(folder, force_icon=True)
            with Image.open(folder / "poster.ico") as icon:
                icon.verify()


    def test_new_archive_folder_name_includes_year(self):
        from app import make_movie_folder_name
        self.assertEqual(make_movie_folder_name("Dune: Part Two", 2024), "Dune- Part Two (2024)")

    def test_same_title_different_years_are_not_duplicates(self):
        from pathlib import Path
        from app import MovieItem, find_duplicate_movie
        items = [
            MovieItem("Anna (2013)", 2013, "Anna", False, Path("/archive/Anna (2013)")),
        ]
        self.assertIsNone(find_duplicate_movie(items, "Anna", 2019))
        self.assertIsNotNone(find_duplicate_movie(items, "Anna", 2013))

    def test_archive_scan_discovers_all_immediate_movie_folders(self):
        import tempfile
        from pathlib import Path
        from app import discover_movie_folders
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "Dune (2021)").mkdir()
            (root / "Dune (1984)").mkdir()
            (root / "Not a movie file.txt").write_text("x")
            (root / "The Thing (1982)").mkdir()
            found = discover_movie_folders(root)
            self.assertEqual([x.folder_name for x in found], [
                "Dune (1984)", "Dune (2021)", "The Thing (1982)"
            ])
            years = {x.folder_name: x.year for x in found}
            self.assertEqual(years["Dune (1984)"], 1984)
            self.assertEqual(years["Dune (2021)"], 2021)

    def test_sanitize_invalid_windows_folder_characters(self):
        from app import sanitize_movie_title
        self.assertEqual(sanitize_movie_title("Movie: Part/Two?"), "Movie- Part-Two-")

    def test_folder_name_without_year_is_supported(self):
        from app import make_movie_folder_name
        self.assertEqual(make_movie_folder_name("Unknown Year Movie"), "Unknown Year Movie")


    def test_public_release_does_not_hardcode_a_personal_archive_path(self):
        from app import DEFAULT_ROOT
        self.assertEqual(DEFAULT_ROOT, "")

    def test_library_layout_accepts_parent_or_movies_folder(self):
        import tempfile
        from pathlib import Path
        from app import resolve_library_layout
        with tempfile.TemporaryDirectory() as temp:
            library = Path(temp) / "Movie Library"
            movies = library / "Movies"
            movies.mkdir(parents=True)
            (movies / "Dune (2021)").mkdir()
            self.assertEqual(resolve_library_layout(library), (library.resolve(), movies.resolve()))
            self.assertEqual(resolve_library_layout(movies), (library.resolve(), movies.resolve()))

    def test_library_root_named_movies_prefers_nested_movies_folder(self):
        import tempfile
        from pathlib import Path
        from app import resolve_library_layout
        with tempfile.TemporaryDirectory() as temp:
            library = Path(temp) / "Movies"
            movies = library / "Movies"
            movies.mkdir(parents=True)
            self.assertEqual(resolve_library_layout(library), (library.resolve(), movies.resolve()))

    def test_empty_library_can_initialize_movies_folder(self):
        import tempfile
        from pathlib import Path
        from app import resolve_library_layout
        with tempfile.TemporaryDirectory() as temp:
            library = Path(temp) / "New Library"
            library.mkdir()
            lib, movies = resolve_library_layout(library, create_movies=True)
            self.assertEqual(lib, library.resolve())
            self.assertTrue(movies.is_dir())
            self.assertEqual(movies.name, "Movies")

    def test_category_link_points_to_original_without_copying(self):
        import tempfile
        from pathlib import Path
        from app import create_directory_junction, is_directory_link, remove_directory_junction
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "Movies" / "Inception (2010)"
            target.mkdir(parents=True)
            video = target / "Inception.mkv"
            video.write_bytes(b"video-data")
            link = root / "Actors" / "Leonardo DiCaprio" / "Inception (2010)"
            result = create_directory_junction(link, target)
            self.assertEqual(result, "CREATED")
            self.assertTrue(is_directory_link(link))
            self.assertTrue((link / "Inception.mkv").is_file())
            self.assertTrue((link / "Inception.mkv").samefile(video))
            self.assertEqual(create_directory_junction(link, target), "EXISTS")
            self.assertTrue(remove_directory_junction(link, expected_target=target))
            self.assertTrue(video.is_file())
            self.assertFalse(link.exists())

    def test_tmdb_category_metadata_extracts_directors_cast_collection_genres(self):
        from app import extract_movie_category_metadata
        details = {
            "credits": {
                "crew": [
                    {"job": "Director", "name": "Christopher Nolan"},
                    {"job": "Writer", "name": "Jonathan Nolan"},
                    {"job": "Director", "name": "Christopher Nolan"},
                ],
                "cast": [
                    {"name": "Leonardo DiCaprio"},
                    {"name": "Joseph Gordon-Levitt"},
                ],
            },
            "belongs_to_collection": {"name": "Inception Collection"},
            "genres": [{"name": "Science Fiction"}, {"name": "Thriller"}],
        }
        metadata = extract_movie_category_metadata(details)
        self.assertEqual(metadata["directors"], ["Christopher Nolan"])
        self.assertEqual(metadata["actors"], ["Leonardo DiCaprio", "Joseph Gordon-Levitt"])
        self.assertEqual(metadata["collection"], "Inception Collection")
        self.assertEqual(metadata["genres"], ["Science Fiction", "Thriller"])

    def test_unique_exact_title_only(self):
        candidates = [
            {"id": 1, "title": "Anna", "original_title": "Anna", "poster_path": "/a.jpg", "release_date": "2013-01-01"},
            {"id": 2, "title": "Anna", "original_title": "Anna", "poster_path": "/b.jpg", "release_date": "2019-01-01"},
        ]
        # Caller must pass only candidates already filtered to the folder's exact year.
        match = find_unique_exact_match("Anna", [candidates[0]])
        self.assertEqual(match["id"], 1)
        self.assertIsNone(find_unique_exact_match("Anna", candidates))

if __name__ == "__main__":
    unittest.main()
