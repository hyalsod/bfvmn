int a3(int a, int b, int c) { return a + b + c; }
int main_(void) {
    int i, s = 0;
    for (i = 0; i < 5; i = i + 1) { s = s + i * i; }
	int a = s + a3(1, 2, 3);
	printf("%d",a);
    return 0;
}
