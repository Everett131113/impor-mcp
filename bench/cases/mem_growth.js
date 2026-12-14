const keep = [];
for (let i = 0; i < 100; i++) {
  keep.push(new Array(400000).fill(i));
}
console.log(keep.length);
