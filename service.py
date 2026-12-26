import os
import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs
import time
import json
from datetime import datetime

ADDON_ID = 'service.library.nfosync'
ADDON = xbmcaddon.Addon()

# Seconds to wait before retrying a task
RETRY_POSTPONED = 60
RETRY_SHARES_UNAVAILABLE = 300

# Everything a Full Refresh handles. TV shows have no watched status of their own ('set' is None).
WATCHED_PROPERTIES = ['playcount', 'resume', 'lastplayed']
LIBRARY_TYPES = [
    {'kind': 'movie', 'label': 'Movies', 'key': 'movies', 'id': 'movieid', 'get': 'VideoLibrary.GetMovies',
     'refresh': 'VideoLibrary.RefreshMovie', 'set': 'VideoLibrary.SetMovieDetails',
     'properties': ['file']},
    {'kind': 'musicvideo', 'label': 'Music Videos', 'key': 'musicvideos', 'id': 'musicvideoid', 'get': 'VideoLibrary.GetMusicVideos',
     'refresh': 'VideoLibrary.RefreshMusicVideo', 'set': 'VideoLibrary.SetMusicVideoDetails',
     'properties': ['file']},
    {'kind': 'tvshow', 'label': 'TV Shows', 'key': 'tvshows', 'id': 'tvshowid', 'get': 'VideoLibrary.GetTVShows',
     'refresh': 'VideoLibrary.RefreshTVShow', 'set': None,
     'properties': ['file']},
    {'kind': 'episode', 'label': 'Episodes', 'key': 'episodes', 'id': 'episodeid', 'get': 'VideoLibrary.GetEpisodes',
     'refresh': 'VideoLibrary.RefreshEpisode', 'set': 'VideoLibrary.SetEpisodeDetails',
     'properties': ['file', 'season', 'episode']},
]

class ImportIncomplete(Exception):
    """The import could not check the whole library, so it must not count as done."""

class Logger:
    def log(self, msg, level=xbmc.LOGINFO):
        try:
            xbmc.log(f"[{ADDON_ID}] {msg}", level)
        except UnicodeEncodeError:
            # Fallback for systems/files with encoding issues
            sanitized = msg.encode('utf-8', 'replace').decode('utf-8')
            xbmc.log(f"[{ADDON_ID}] {sanitized}", level)

    def notify(self, header, message, icon=xbmcgui.NOTIFICATION_INFO, time=5000):
        if ADDON.getSettingBool('show_notifications') and not xbmc.Player().isPlayingVideo():
            xbmcgui.Dialog().notification(header, message, icon, time)

logger = Logger()

def get_setting_int(id):
    try:
        return int(ADDON.getSettingInt(id))
    except:
        return 0

def get_last_run(key):
    last_run_str = ADDON.getSetting(key)
    if not last_run_str:
        return 0
    try:
        return float(last_run_str)
    except:
        return 0

def set_last_run(key, timestamp):
    ADDON.setSetting(key, str(timestamp))

def json_rpc(method, params=None):
    if params is None:
        params = {}
    payload = {
        'jsonrpc': '2.0',
        'method': method,
        'params': params,
        'id': 1
    }
    response = xbmc.executeJSONRPC(json.dumps(payload))
    return json.loads(response)

def json_rpc_batch(payloads):
    if not payloads:
        return []
    # Wrap in single list for batch request
    json_payload = json.dumps(payloads)
    response = xbmc.executeJSONRPC(json_payload)
    return json.loads(response)

class NFOSyncService(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.next_run_import = 0
        self.next_run_export = 0
        self.next_run_clean = 0
        self.clean_pending = False # An "After Import" clean-up is waiting for playback to stop
        self.not_started_reason = ''
        self.update_schedule()

    def onSettingsChanged(self):
        self.update_schedule()

    def update_schedule(self):
        # Update Import Schedule
        if ADDON.getSettingBool('import_enabled'):
            interval = get_setting_int('import_interval')
            last_run = get_last_run('last_run_import')
            if last_run == 0:
                self.next_run_import = time.time() + 60
            else:
                self.next_run_import = last_run + (interval * 3600)
        else:
            self.next_run_import = 0

        # Update Export Schedule
        if ADDON.getSettingBool('export_enabled'):
            interval = get_setting_int('export_interval')
            last_run = get_last_run('last_run_export')
            if last_run == 0:
                self.next_run_export = time.time() + 60
            else:
                self.next_run_export = last_run + (interval * 3600)
        else:
            self.next_run_export = 0

        # Update Clean Schedule
        if ADDON.getSettingBool('clean_enabled') and ADDON.getSetting('clean_schedule_type') == 'On Schedule':
            interval = get_setting_int('clean_interval')
            last_run = get_last_run('last_run_clean')
            if last_run == 0:
                self.next_run_clean = time.time() + 60
            else:
                self.next_run_clean = last_run + (interval * 3600)
        elif ADDON.getSettingBool('clean_enabled') and self.clean_pending:
            self.next_run_clean = time.time() + RETRY_POSTPONED
        else:
            self.next_run_clean = 0

        logger.log(f"Schedule updated. Import: {self.fmt_time(self.next_run_import)}, Export: {self.fmt_time(self.next_run_export)}, Clean: {self.fmt_time(self.next_run_clean)}")

    def fmt_time(self, ts):
        if ts == 0: return "Disabled/Manual"
        return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')

    def wait_for_scan(self):
        # Wait a moment for scan to potentially start
        count = 0
        while count < 10:
            if xbmc.getCondVisibility('Library.IsScanningVideo'):
                break
            xbmc.sleep(1000)
            count += 1

        # Wait for scan to finish
        while xbmc.getCondVisibility('Library.IsScanningVideo') and not self.abortRequested():
            xbmc.sleep(1000)

    def find_nfos(self, kind, file_path):
        """Returns the item's folder and the NFO paths that may belong to it."""
        sep = '/' if '://' in file_path else os.path.sep

        if kind == 'tvshow':
            folder = file_path.rstrip('/\\') + sep
            return folder, [folder + 'tvshow.nfo']

        is_stack = file_path.startswith('stack://')
        if is_stack:
            # stack://<file 1> , <file 2> (commas inside file names are doubled)
            file_path = file_path[len('stack://'):].split(' , ')[0].replace(',,', ',')

        folder = os.path.dirname(file_path).rstrip('/\\') + sep
        base = os.path.splitext(file_path)[0]
        nfos = [base + '.nfo']
        if kind != 'episode':
            nfos.append(folder + 'movie.nfo')
        if is_stack:
            # The NFO may be named after the title without the part suffix: "Movie.nfo" for "Movie.cd1.mkv"
            first_name = os.path.basename(base).lower()
            for name in xbmcvfs.listdir(folder)[1]:
                title, ext = os.path.splitext(name)
                if ext.lower() == '.nfo' and first_name.startswith(title.lower()) and folder + name not in nfos:
                    nfos.append(folder + name)
        return folder, nfos

    def should_refresh(self, kind, file_path, last_run):
        if not file_path: return False

        folder, nfos = self.find_nfos(kind, file_path)
        found = False
        for nfo_path in nfos:
            if xbmcvfs.exists(nfo_path):
                mtime = xbmcvfs.Stat(nfo_path).st_mtime()
                if mtime > last_run:
                    logger.log(f"DETECTED CHANGE: {nfo_path} (mtime {mtime} > last_run {last_run})")
                    return True
                if mtime > 0:
                    found = True

        # An unreachable NFO looks the same as a missing one, so make sure the share is still there
        if not found and not xbmcvfs.exists(folder) and not self.are_shares_available():
            raise ImportIncomplete("Share became unavailable while checking NFOs")

        return False

    def wait_while_scanning(self):
        if xbmc.getCondVisibility('Library.IsScanningVideo'):
            logger.log("Library is currently scanning. Waiting for it to finish...")
            start_wait = time.time()
            while xbmc.getCondVisibility('Library.IsScanningVideo') and not self.abortRequested():
                xbmc.sleep(1000)
                if time.time() - start_wait > 30: # Log every 30s
                    logger.log("Still waiting for library scan to finish...")
                    start_wait = time.time()
            logger.log("Library scan finished. Proceeding...")

    def acquire_lock(self):
        # Use Home Window (10000) property as a specialized, ephemeral lock
        # This is memory-only and auto-clears on Kodi restart/crash
        is_running = xbmcgui.Window(10000).getProperty('service.library.nfosync.sync_active')
        if is_running == 'true':
            return False

        xbmcgui.Window(10000).setProperty('service.library.nfosync.sync_active', 'true')
        return True

    def release_lock(self):
        xbmcgui.Window(10000).setProperty('service.library.nfosync.sync_active', 'false')

    def are_shares_available(self):
        try:
            # Get video sources
            sources_response = json_rpc('Files.GetSources', {'media': 'video'})
            if 'result' in sources_response and 'sources' in sources_response['result']:
                for source in sources_response['result']['sources']:
                    path = source['file']
                    # Ignore addons and special paths if needed, but usually we want to check everything
                    # especially network shares (smb://, nfs://)
                    # Note: xbmcvfs.exists handles most protocols supported by Kodi
                    if not xbmcvfs.exists(path):
                        logger.log(f"Share unavailable: {path} ({source['label']})", xbmc.LOGWARNING)
                        return False
            return True
        except Exception as e:
            logger.log(f"Error checking shares: {e}", xbmc.LOGERROR)
            # If we fail to check, assume unsafe to clean? Or safe?
            # Safer to return False
            return False

    def check_preconditions(self):
        if self.acquire_lock():
            try:
                if xbmc.Player().isPlaying():
                    self.not_started_reason = "Media is playing"
                    logger.log("Media is playing. Postponing task.")
                    self.release_lock()
                    return False
                self.wait_while_scanning()
                if self.abortRequested():
                    self.release_lock()
                    return False
                # Playback may have started while waiting for the scan
                if xbmc.Player().isPlaying():
                    self.not_started_reason = "Media is playing"
                    logger.log("Media started playing. Postponing task.")
                    self.release_lock()
                    return False
                return True
            except:
                self.release_lock()
                raise
        else:
            self.not_started_reason = "Another task is in progress"
            logger.log("Task ignored: Another task is already in progress.")
            return False

    # The run_* methods return False if the task could not start (see not_started_reason)
    def run_import(self):
        if not self.check_preconditions():
            # Postpone
            self.next_run_import = time.time() + RETRY_POSTPONED
            return False

        completed = False
        try:
            # Without the shares every NFO looks unchanged
            if not self.are_shares_available():
                self.not_started_reason = "Share not available"
                logger.log("Import postponed because one or more shares are unavailable.", xbmc.LOGWARNING)
                return False

            import_type_str = ADDON.getSetting('import_type')
            logger.log(f"Starting Import. Type: {import_type_str}")
            logger.notify("NFO Sync", "Starting Import", xbmcgui.NOTIFICATION_INFO)

            start_time = time.time()

            # Import (Scan New Only) is index 0 (assuming based on order or string check)
            # labelenum values="Scan New Only|Full Refresh"
            if import_type_str == "Scan New Only":
                xbmc.executebuiltin('UpdateLibrary(video)')
                logger.log("Triggered UpdateLibrary (Scan)")
                self.wait_for_scan()
            elif import_type_str == "Full Refresh":
                self.refresh_library()

            if self.abortRequested():
                raise ImportIncomplete("Kodi is shutting down")

            set_last_run('last_run_import', start_time)
            completed = True
            logger.log("Import Completed")
            logger.notify("NFO Sync", "Import Completed", xbmcgui.NOTIFICATION_INFO)

        except ImportIncomplete as e:
            # last_run stays unchanged, so the next import checks the same NFOs again
            logger.log(f"Import incomplete, will retry: {e}", xbmc.LOGWARNING)
            logger.notify("NFO Sync", "Import Incomplete, Will Retry", xbmcgui.NOTIFICATION_WARNING)

        finally:
            self.release_lock()
            self.update_schedule()
            if not completed:
                self.next_run_import = time.time() + RETRY_SHARES_UNAVAILABLE

        # Check for chained Clean-up
        if completed and ADDON.getSettingBool('clean_enabled') and ADDON.getSetting('clean_schedule_type') == 'After Import':
            logger.log("Triggering Clean-up after Import...")
            self.run_clean()

        return True

    def run_export(self):
        if not self.check_preconditions():
            self.next_run_export = time.time() + RETRY_POSTPONED
            return False

        try:
            logger.log("Starting Export")
            logger.notify("NFO Sync", "Starting Export", xbmcgui.NOTIFICATION_INFO)
            start_time = time.time()

            # ExportLibrary(video, true, true, true, true), waiting until it is done
            xbmc.executebuiltin('ExportLibrary(video,true,true,true,true)', True)

            set_last_run('last_run_export', start_time)
            logger.log("Export Completed")
            logger.notify("NFO Sync", "Export Completed", xbmcgui.NOTIFICATION_INFO)

        finally:
            self.release_lock()
            self.update_schedule()

        return True

    def run_clean(self):
        if not self.check_preconditions():
            self.clean_pending = True
            self.next_run_clean = time.time() + RETRY_POSTPONED
            return False

        self.clean_pending = False

        # Check sources if enabled
        if ADDON.getSettingBool('clean_check_sources') and not self.are_shares_available():
            logger.log("Clean-up aborted because one or more shares are unavailable.", xbmc.LOGWARNING)
            logger.notify("NFO Sync", "Clean-up Aborted (Missing Shares)", xbmcgui.NOTIFICATION_WARNING)
            # Skip this run: try again after a full interval, or after the next import.
            if ADDON.getSetting('clean_schedule_type') == 'On Schedule':
                self.next_run_clean = time.time() + (get_setting_int('clean_interval') * 3600)
            else:
                self.next_run_clean = 0
            self.release_lock()
            return True

        try:
            logger.log("Starting Clean-up")
            logger.notify("NFO Sync", "Cleaning Library", xbmcgui.NOTIFICATION_INFO)
            start_time = time.time()

            xbmc.executebuiltin('CleanLibrary(video)')
            self.wait_for_scan()

            set_last_run('last_run_clean', start_time)
            logger.log("Clean-up Completed")
            logger.notify("NFO Sync", "Clean-up Completed", xbmcgui.NOTIFICATION_INFO)

        finally:
            self.release_lock()
            self.update_schedule()

        return True

    def get_items(self, lib, properties):
        response = json_rpc(lib['get'], {'properties': properties})
        if 'result' not in response:
            raise ImportIncomplete(f"{lib['get']} failed: {response.get('error')}")
        return response['result'].get(lib['key'], [])

    def item_key(self, item):
        # Refreshing gives an item a new library ID, so items are recognised by file.
        # Season and episode tell apart the episodes of a multi-episode file.
        return (item['file'], item.get('season'), item.get('episode'))

    def refresh_library(self):
        logger.log("Starting Library Refresh (JSON-RPC) - Smart Mode")

        last_run = get_last_run('last_run_import')
        use_smart_sync = ADDON.getSettingBool('import_smart_sync')
        preserve_watched = ADDON.getSettingBool('import_preserve_watched')

        logger.log(f"Smart Sync Enabled: {use_smart_sync}, Preserve Watched Status: {preserve_watched}")
        if use_smart_sync:
            logger.log(f"Checking for NFOs modified since timestamp: {last_run}")
        else:
            logger.log("Smart Sync disabled. Forcing refresh of ALL items.")

        # Check everything first, so that nothing is changed if a share goes away halfway
        to_refresh = []
        for lib in LIBRARY_TYPES:
            properties = lib['properties'] + (WATCHED_PROPERTIES if lib['set'] else [])
            items = self.get_items(lib, properties)
            logger.log(f"Analyzing {len(items)} {lib['label']} for changes...")

            changed = []
            for item in items:
                if self.abortRequested():
                    raise ImportIncomplete("Kodi is shutting down")
                if use_smart_sync and last_run > 0 and not self.should_refresh(lib['kind'], item['file'], last_run):
                    continue
                changed.append(item)

            logger.log(f"=== {lib['label']} Report: Total {len(items)}, Processed {len(changed)}, Skipped {len(items) - len(changed)} ===")
            to_refresh.append((lib, changed))

        for lib, changed in to_refresh:
            for item in changed:
                logger.log(f"Queuing refresh for: {item['label']}")
            self.send_batches(lib['refresh'], [{lib['id']: item[lib['id']], 'ignorenfo': False} for item in changed])

        # Scan for new items as well. Kodi runs the scan after the refreshes queued above.
        # UpdateLibrary would cancel a scan that is already running, so let that finish first.
        self.wait_while_scanning()
        logger.log("Triggering final UpdateLibrary scan for new files...")
        xbmc.executebuiltin('UpdateLibrary(video)')
        self.wait_for_scan()

        if preserve_watched:
            logger.log("Restoring Watched Status...")
            for lib, changed in to_refresh:
                if lib['set']:
                    self.restore_watched(lib, changed)
            logger.log("Watched Status Restoration Completed.")

        if not self.are_shares_available():
            raise ImportIncomplete("Share became unavailable during the refresh")

    def restore_watched(self, lib, items):
        watched = [i for i in items if i.get('playcount', 0) > 0 or i.get('resume', {}).get('position', 0) > 0]
        if not watched:
            return

        logger.log(f"Restoring status for {len(watched)} {lib['label']}...")
        new_ids = {self.item_key(i): i[lib['id']] for i in self.get_items(lib, lib['properties'])}
        params = []
        for item in watched:
            new_id = new_ids.get(self.item_key(item))
            if new_id is None:
                logger.log(f"Cannot restore status, no longer in library: {item['label']}", xbmc.LOGWARNING)
                continue
            details = {name: item[name] for name in WATCHED_PROPERTIES if name in item}
            details[lib['id']] = new_id
            params.append(details)
        self.send_batches(lib['set'], params)

    def send_batches(self, method, params_list, size=100):
        for start in range(0, len(params_list), size):
            batch = [{'jsonrpc': '2.0', 'method': method, 'params': params, 'id': start + i}
                     for i, params in enumerate(params_list[start:start + size])]
            for response in json_rpc_batch(batch):
                if 'error' in response:
                    logger.log(f"{method} failed: {response}", xbmc.LOGWARNING)

    def run(self):
        logger.log("Service Started")

        # Check and run Sync on Startup (IMPORT ONLY)
        if ADDON.getSettingBool('import_enabled') and ADDON.getSettingBool('import_on_startup'):
            logger.log("Import on Startup Enabled. Waiting 30s for system to settle...")
            if not self.waitForAbort(30):
                logger.log("Triggering Startup Import...")
                self.run_import()

        while not self.abortRequested():
            now = time.time()

            # Check Import
            if self.next_run_import > 0 and now >= self.next_run_import:
                self.run_import()
                now = time.time()

            # Check Export
            if self.next_run_export > 0 and now >= self.next_run_export:
                self.run_export()
                now = time.time()

            # Check Clean
            if self.next_run_clean > 0 and now >= self.next_run_clean:
                self.run_clean()

            # Check every 10 seconds
            if self.waitForAbort(10):
                break

if __name__ == '__main__':
    service = NFOSyncService()
    service.run()
