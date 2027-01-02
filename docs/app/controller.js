// For the version before usb.js, like profiles.js.
document.getElementById('title').textContent = 'Only part of an update arrived';
document.getElementById('page').innerHTML = '<p>Check your internet connection, then reload this page. Nothing was sent to your controller.</p>';
throw new Error('Files from two versions');
export let DEVICE_FILTER, PROFILES, SLOTS, TARGETS, PADDLES, ZONES, RATES, LIGHT_MODES, RUMBLE_MODES, TRAVEL, NOTHING, FRONT, MAX_PRESS, decode, mapping, plain, bind, describe, pickInterface, FIELDS, same, changes, putBackField, putBack, Controller;
