import { FUSION } from '@arcaege/caca';
import { showCard } from './cad.js';

// The Fusion preview card on the review pages (root/_rv_fusion.html).
export const init = (card) => showCard(card, FUSION, 'fusion');
