import xbmc
import xbmcgui
from service import NFOSyncService, logger

if __name__ == '__main__':
    options = ['Import (from NFOs)', 'Export (to NFOs)', 'Clean Library']
    ret = xbmcgui.Dialog().select('NFO Sync Manual Trigger', options)

    if ret >= 0:
        service = NFOSyncService()
        if ret == 0:
            logger.log("Manual Trigger: Import")
            started = service.run_import()
        elif ret == 1:
            logger.log("Manual Trigger: Export")
            started = service.run_export()
        elif ret == 2:
            logger.log("Manual Trigger: Clean")
            started = service.run_clean()

        # The user just asked for this, so answer even during playback
        if not started:
            xbmcgui.Dialog().notification('NFO Sync', f'Not started: {service.not_started_reason}', xbmcgui.NOTIFICATION_WARNING)
