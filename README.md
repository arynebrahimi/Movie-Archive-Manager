# Movie Archive Manager

**A Windows desktop application for organizing a personal movie library without storing duplicate movie files.**

[فارسی](README_FA.md) · English

## Overview

Movie Archive Manager keeps one physical copy of each movie in the main `Movies` folder and creates additional browsing paths for directors, actors, collections, and genres.

The category folders use **Windows directory junctions** (`mklink /J`). A junction points to the original movie folder; it does not copy the video, poster, or other files. The same movie can therefore appear under several categories while occupying storage only once.

The application also includes poster management features: TMDB search, manual poster import, poster/icon generation, and folder icon repair.

## Features

- Select any library location; no personal drive path is hard-coded.
- Scan movie folders directly inside the library's `Movies` directory.
- Add a new movie folder using its title and release year.
- Search TMDB for movie posters and metadata.
- Import a poster from a local image file or a direct image URL.
- Generate or repair `poster.jpg`, `poster.ico`, and `desktop.ini`.
- Build linked category indexes for:
  - `Directors`
  - `Actors` (the first 10 billed cast members returned by TMDB)
  - `Collections` (TMDB's `belongs_to_collection` value)
  - `Genres`
- Enter category metadata manually when a movie is missing from TMDB or its credits are incomplete.
- Cache retrieved metadata in JSON and write a CSV report for each category-indexing run.
- Keep movies with the same title but different release years separate.
- Use strict title and exact-year matching for automatic TMDB matching. Ambiguous same-year matches are not silently selected.

## How the library is organized

Recommended layout:

```text
Movie Library/
├── Movies/                         # The only physical movie folders
│   ├── Inception (2010)/
│   │   ├── Inception.mkv
│   │   ├── poster.jpg
│   │   ├── poster.ico
│   │   └── desktop.ini
│   └── Interstellar (2014)/
├── Directors/                      # Junctions to folders under Movies
│   └── Christopher Nolan/
│       ├── Inception (2010)/       # Junction, not a second copy
│       └── Interstellar (2014)/    # Junction, not a second copy
├── Actors/
│   └── Leonardo DiCaprio/
│       └── Inception (2010)/       # Junction
├── Collections/
├── Genres/
└── Database/
    ├── movie_metadata.json
    └── category_index_report_*.csv
```

If your current structure is `I:\Movies\Movies`, select `I:\Movies` as the **Library root**. You can also select the `Movies` folder itself; the application resolves either selection.

> **Important:** Opening a movie through a category junction opens the original folder. Editing or deleting a video through that path changes the original file in `Movies` too. Add, move, rename, and delete actual movie folders from `Movies`, not from category views.

## Requirements

- Windows 10 or Windows 11.
- Python 3.10 or newer, with Tcl/Tk (included with the standard Python installer for Windows).
- An NTFS-formatted local drive is recommended for the library because Windows directory junctions require filesystem support for reparse points.
- Internet access for TMDB searches, poster downloads, and package installation.
- A TMDB API Read Access Token for automatic metadata and poster lookup.

Python dependencies:

- `requests`
- `Pillow`

## Installation

### Option A — Run the Windows launcher

1. Download the project ZIP from GitHub and extract it to a permanent folder, for example `C:\Tools\MovieArchiveManager`.
2. Install Python 3.10 or newer if it is not already installed. During installation, enable **Add Python to PATH**.
3. Double-click `Run_Movie_Archive_Manager.bat`.
4. On the first run, the launcher creates a local `.venv` virtual environment and installs the packages from `requirements.txt`.
5. The application window opens. Select your library root with **Browse…**.

The launcher keeps dependencies inside `.venv`; it does not need to install the project's packages globally.

### Option B — Run from a terminal

Open Command Prompt in the project folder and run:

```bat
py -3.10 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python app.py
```

If you use a later Python version, replace `-3.10` with the version installed on your computer, for example `-3.12`.

## First-time setup

### 1. Choose the library root

1. Start the application.
2. Click **Browse…**.
3. Select the parent folder that contains `Movies`, or select the existing `Movies` folder itself.
4. Click **Scan archive**.

The application scans only immediate movie subfolders inside the canonical `Movies` directory. It does not scan the category folders as separate movies.

### 2. Configure TMDB

1. Sign in to [The Movie Database (TMDB)](https://www.themoviedb.org/).
2. Open your account settings and create or view an API credential.
3. Copy the **API Read Access Token** (Bearer token).
4. Paste it into **TMDB Read Access Token** in the application.
5. Click **Save token**, then **Test connection**.

The token is saved locally as `tmdb_token.txt` beside the application. It is plain text, so keep it private. The repository's `.gitignore` excludes this file; never commit your token or share screenshots that reveal it.

### 3. Build category folders

1. Click **Update category folders**.
2. Review the confirmation showing how many movie folders will be processed.
3. Confirm and allow the background operation to finish.
4. Open the library root in File Explorer to see `Directors`, `Actors`, `Collections`, and `Genres`.
5. Review the latest report in `Database` if some movies were skipped or had errors.

For each movie, the application uses the folder title and its release year to search TMDB. If a safe exact-title/exact-year match is found, it retrieves the director, cast, collection, and genres, then creates junctions to the original movie folder.

### 4. Handle movies that TMDB cannot match

1. Select the movie in the application's movie list.
2. Click **Edit movie metadata**.
3. Enter the director name(s), actor name(s), collection, and genre(s).
4. Separate multiple directors, actors, or genres with commas. The collection field accepts one collection name.
5. Click **Save metadata**.
6. Click **Update category folders** again to create the corresponding junctions.

Movies without a year can also be categorized manually. Automatic TMDB matching requires a year in the folder name.

## Everyday workflow

### Add a new movie

1. Click **Add new movie…**.
2. Enter the movie title and its four-digit release year.
3. Click **Create movie folder**. The new folder is created under `Movies` using the format `Title (Year)`.
4. Copy or move the video file into that folder yourself. The application creates the folder; it does not automatically move or rename video files.
5. Select the new movie and add its poster using TMDB search or **Import poster file…**. You can also use **Poster image URL** with a direct image URL.
6. Click **Update category folders** so the new movie is indexed under its director, actors, collection, and genres.

### Refresh the category indexes

After adding movies or editing metadata, click **Scan archive** and then **Update category folders**. Metadata already cached in `Database\movie_metadata.json` is reused when it is still valid for the movie's folder year.

### Poster management

- **Search exact year:** searches TMDB using the folder's release year.
- **Search all years (manual):** displays candidates from other years for manual review. A different-year result must be explicitly confirmed before it is applied to the selected movie folder.
- **Import poster file…:** imports a local image file.
- **Poster image URL / Import URL:** downloads an image from a direct HTTP(S) image URL; a normal movie webpage URL is not sufficient.
- **Repair icon:** rebuilds the folder icon from the existing `poster.jpg`.

The poster workflow creates or updates `poster.jpg`, `poster.ico`, and `desktop.ini` inside the movie's original folder. Because category entries point to that folder, the poster is visible through every category path as well.

## Matching and duplicate rules

- A folder named `Movie Name (2010)` is treated as a 2010 release.
- `Movie Name (2010)` and `Movie Name (2020)` are different movies and are never merged just because their titles match.
- Automatic TMDB matching requires the exact folder year and a normalized exact title/original-title match.
- If multiple exact-title candidates exist in the same year, the application only auto-selects when TMDB vote/popularity data show a sufficiently clear lead. Otherwise, manual review is required.
- A movie folder without a year can be indexed after its category metadata is entered manually.

For best automatic matching, name folders in this format:

```text
Movie Title (YYYY)
```

## Data files and privacy

| File | Purpose | Should it be committed to GitHub? |
|---|---|---|
| `app.py` | Application source code | Yes |
| `requirements.txt` | Python dependencies | Yes |
| `test_archive_manager.py` | Automated tests | Yes |
| `tmdb_token.txt` | Your private TMDB token | **No** |
| `settings.json` | Your local last-used library path | **No** |
| `Database/movie_metadata.json` | Metadata cache for your library | No; keep with your library |
| `Database/category_index_report_*.csv` | Per-run processing reports | No; keep with your library |

TMDB receives movie-title/year search requests and API requests for metadata/posters. Your local video files are not uploaded by this application.

## Troubleshooting

**The application says that no `Movies` folder exists.**  
Select the parent folder that contains `Movies`, or select the existing `Movies` folder itself. Do not select an unrelated folder containing your individual movie directories unless it is named `Movies`.

**TMDB returns an authentication error (HTTP 401).**  
Check that you copied the API Read Access Token, not a different API key, and save it again.

**A movie is not found or is skipped.**  
Check that the folder title and year are correct. If TMDB has no safe exact match, use **Edit movie metadata** and run **Update category folders** again.

**A category link cannot be created because a folder already exists.**  
The application does not overwrite a normal folder or file at the intended junction path. Review the conflicting folder manually before changing it.

**Junction creation fails.**  
Check that the library is on a supported local filesystem (NTFS recommended), that the drive is available, and that your Windows account can create folders there.

**The folder icon does not refresh immediately.**  
Windows Explorer may cache folder icons. Close and reopen the folder, refresh Explorer, or restart Explorer if needed.

**The launcher cannot install packages.**  
Check your internet connection and confirm that Python 3.10+ is installed. You can also run the terminal installation commands above to see the full error message.

## Run the tests

From the project folder:

```bat
python -m py_compile app.py
python -m unittest -v test_archive_manager
```

The test suite covers title/year matching, separation of same-title movies with different years, metadata extraction, poster/icon creation, library layout resolution, and directory-link behavior. Run and validate the application on Windows before using it on your main archive.

## AI development disclosure

**This project was created with the assistance of generative AI.** The application code, automated tests, and documentation were generated and iteratively refined through AI-assisted development based on the project requirements, with human direction and review.

## TMDB notice

This product uses the TMDB API for movie metadata and poster information. It is not endorsed or certified by TMDB.

## License

No open-source license has been selected for this repository yet. Add a license file if you want to grant others explicit permission to use, modify, and redistribute the project.

## Publish this project to GitHub

1. Create a new, empty repository on GitHub. Do not add a second README or `.gitignore` during repository creation.
2. Extract this project package into a local folder.
3. Open a terminal in that folder and run:

   ```bash
   git init
   git add .
   git status
   git commit -m "Initial release: Movie Archive Manager 2.2.0"
   git branch -M main
   git remote add origin https://github.com/YOUR-USERNAME/YOUR-REPOSITORY.git
   git push -u origin main
   ```

4. Replace the example remote URL with your repository URL. Before committing, review `git status` and confirm that `tmdb_token.txt`, `settings.json`, `.venv`, and personal movie-library data are not included.
5. GitHub Actions will run the automated tests on Windows for the configured Python versions after you push.

You can also use GitHub Desktop: choose **Add an Existing Repository**, select the extracted project folder, commit the files, then publish/push the repository.
