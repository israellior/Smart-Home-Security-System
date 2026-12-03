import { Router } from 'express';
import { me, signOutEverywhere, updateMe, deleteAccount } from '../controllers/authController.js';
import { requireAuth } from '../middleware/auth.js';

// Signing in, creating an account and passwords are Amazon Cognito's - its
// pages at auth.porchl.stream - so there is no /login or /register here.
export const authRoutes = Router();

authRoutes.get('/me', requireAuth, me);
authRoutes.patch('/me', requireAuth, updateMe);
authRoutes.delete('/me', requireAuth, deleteAccount);
authRoutes.post('/sign-out-everywhere', requireAuth, signOutEverywhere);
