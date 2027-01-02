// The version before usb.js and saved.js asks for this file and controller.js. When its app.js came from the copy
// for offline use, that version can't be used with the other files. Each of the two says so, and keeps it from starting.
document.getElementById('title').textContent = 'Only part of an update arrived';
document.getElementById('page').innerHTML = '<p>Check your internet connection, then reload this page. Nothing was sent to your controller.</p>';
throw new Error('Files from two versions');
export let fromSnapshot, asFile, backup, fit, importFile, points, profiles;
