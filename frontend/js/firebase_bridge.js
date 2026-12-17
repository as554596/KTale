import { initializeApp, getApps } from 'https://www.gstatic.com/firebasejs/10.14.1/firebase-app.js';
import {
    getAuth,
    GoogleAuthProvider,
    signInWithPopup,
    signInWithEmailAndPassword,
    createUserWithEmailAndPassword,
    updateProfile,
    sendPasswordResetEmail,
    signOut,
    onAuthStateChanged
} from 'https://www.gstatic.com/firebasejs/10.14.1/firebase-auth.js';

let firebaseAuth = null;
let readyResolve = null;
const readyPromise = new Promise(resolve => { readyResolve = resolve; });
let initialSettled = false;
const listeners = [];

window.ktaleFirebase = {
    init(config) {
        if (!config || !config.authEnabled || !config.apiKey || !config.authDomain || !config.projectId) {
            if (!initialSettled) {
                initialSettled = true;
                readyResolve(null);
            }
            return false;
        }
        const firebaseConfig = {
            apiKey: config.apiKey,
            authDomain: config.authDomain,
            projectId: config.projectId,
            appId: config.appId || undefined
        };
        const app = getApps().length ? getApps()[0] : initializeApp(firebaseConfig);
        firebaseAuth = getAuth(app);
        onAuthStateChanged(firebaseAuth, (user) => {
            if (!initialSettled) {
                initialSettled = true;
                readyResolve(user || null);
            }
            listeners.forEach(fn => {
                try { fn(user || null); } catch (e) { console.error(e); }
            });
        });
        return true;
    },
    waitUntilReady() {
        return readyPromise;
    },
    onAuthChange(fn) {
        listeners.push(fn);
    },
    getCurrentUser() {
        return firebaseAuth ? firebaseAuth.currentUser : null;
    },
    async getIdToken(forceRefresh = false) {
        if (!firebaseAuth || !firebaseAuth.currentUser) return null;
        return await firebaseAuth.currentUser.getIdToken(forceRefresh);
    },
    async signInWithGoogle() {
        if (!firebaseAuth) throw new Error('Firebase 尚未在伺服器完成設定');
        const provider = new GoogleAuthProvider();
        return await signInWithPopup(firebaseAuth, provider);
    },
    async signInWithEmail(email, password) {
        if (!firebaseAuth) throw new Error('Firebase 尚未在伺服器完成設定');
        return await signInWithEmailAndPassword(firebaseAuth, email, password);
    },
    async signUpWithEmail(email, password, displayName) {
        if (!firebaseAuth) throw new Error('Firebase 尚未在伺服器完成設定');
        const cred = await createUserWithEmailAndPassword(firebaseAuth, email, password);
        if (displayName && cred.user) {
            await updateProfile(cred.user, { displayName });
            await cred.user.getIdToken(true);
        }
        return cred;
    },
    async sendPasswordReset(email) {
        if (!firebaseAuth) throw new Error('Firebase 尚未在伺服器完成設定');
        await sendPasswordResetEmail(firebaseAuth, email);
    },
    async signOutUser() {
        if (firebaseAuth) {
            await signOut(firebaseAuth);
        }
    }
};
