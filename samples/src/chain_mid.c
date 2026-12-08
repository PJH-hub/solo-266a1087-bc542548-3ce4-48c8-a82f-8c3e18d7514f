/* Middle of the indirect chain: references chain_leaf in another member. */
int chain_leaf(void);

int chain_mid(void)
{
    return chain_leaf() + 10;
}
